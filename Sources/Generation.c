// A local reuse hint for a previously hashed package mirror. A missing attribute,
// a writable mapping, a foreign mount or an unfamiliar file type forces a full read.
#include "Generation.h"
#include <CommonCrypto/CommonDigest.h>
#include <fcntl.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/attr.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/vnode.h>
#include <unistd.h>

typedef struct __attribute__((packed, aligned(4))) {
    uint32_t length;
    attribute_set_t attributes;
    attrreference_t name;
    dev_t device;
    fsobj_type_t type;
    struct timespec created, modified, changed;
    uint32_t permissions, generation;
    uint64_t fileID;
    off_t lengthOfData;
} Entry;

static const attrgroup_t fields = ATTR_CMN_RETURNED_ATTRS | ATTR_CMN_NAME |
    ATTR_CMN_DEVID | ATTR_CMN_OBJTYPE | ATTR_CMN_CRTIME | ATTR_CMN_MODTIME |
    ATTR_CMN_CHGTIME | ATTR_CMN_ACCESSMASK | ATTR_CMN_GEN_COUNT | ATTR_CMN_FILEID;

static int visit(int fd, dev_t volume, unsigned depth, CC_SHA256_CTX *hash) {
    if (depth > 128) return 0;
    struct attrlist list = {
        .bitmapcount = ATTR_BIT_MAP_COUNT, .commonattr = fields, .fileattr = ATTR_FILE_DATALENGTH
    };
    enum { capacity = 32 * 1024 };
    char *bytes = malloc(capacity);
    if (!bytes) return 0;
    int ok = 1;
    for (;;) {
        int count = getattrlistbulk(fd, &list, bytes, capacity, FSOPT_PACK_INVAL_ATTRS | FSOPT_ATTR_CMN_EXTENDED);
        if (count < 0) goto invalid;
        if (!count) break;
        size_t position = 0;
        for (int i = 0; i < count; ++i) {
            size_t fixed = offsetof(Entry, lengthOfData);
            if (position % 4 || position > capacity - fixed) goto invalid;
            const Entry *row = (const Entry *)(bytes + position);
            if (row->length < fixed || row->length > capacity - position ||
                (row->attributes.commonattr & fields) != fields ||
                row->device != volume || !row->fileID || row->name.attr_dataoffset < 0) goto invalid;
            if (row->type == VREG) {
                fixed = sizeof(Entry);
                if (row->length < fixed || !row->generation ||
                    !(row->attributes.fileattr & ATTR_FILE_DATALENGTH) || row->lengthOfData < 0) goto invalid;
            }
            size_t start = offsetof(Entry, name) + (size_t)row->name.attr_dataoffset;
            size_t length = row->name.attr_length;
            if (start < fixed || start > row->length || length < 2 || length > row->length - start) goto invalid;
            const char *name = bytes + position + start;
            if (name[length - 1] || memchr(name, 0, length - 1) || memchr(name, '/', length) ||
                !strcmp(name, ".") || !strcmp(name, "..")) goto invalid;
            position += row->length;
            if (depth == 0 && strcmp(name, "checkouts") && strcmp(name, "artifacts")) continue;
            if (depth == 0 && row->type != VDIR) goto invalid;
            CC_SHA256_Update(hash, &depth, sizeof(depth));
            CC_SHA256_Update(hash, name, (CC_LONG)length);
            CC_SHA256_Update(hash, &row->device, (CC_LONG)(fixed - offsetof(Entry, device)));
            if (row->type == VDIR) {
                int child = openat(fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
                if (child < 0) goto invalid;
                int accepted = visit(child, volume, depth + 1, hash);
                if (close(child) || !accepted) goto invalid;
            } else if (row->type == VLNK) {
                char target[PATH_MAX];
                ssize_t n = readlinkat(fd, name, target, sizeof(target));
                if (n <= 0 || (size_t)n >= sizeof(target)) goto invalid;
                target[n] = 0;
                CC_SHA256_Update(hash, target, (CC_LONG)n + 1);
            } else if (row->type != VREG) {
                goto invalid;
            }
        }
    }
    goto end;
invalid:
    ok = 0;
end:
    free(bytes);
    return ok;
}

int package_generation(const char *root, uint8_t result[32]) {
    int fd = open(root, O_RDONLY | O_CLOEXEC | O_DIRECTORY | O_NOFOLLOW);
    if (fd < 0) return 0;
    struct statfs fs;
    struct stat st;
    int ok = !fstatfs(fd, &fs) && (fs.f_flags & MNT_LOCAL) && !strcmp(fs.f_fstypename, "apfs")
        && !fstat(fd, &st);
    if (ok) {
        CC_SHA256_CTX hash;
        CC_SHA256_Init(&hash);
        CC_SHA256_Update(&hash, &fs.f_fsid, sizeof(fs.f_fsid));
        CC_SHA256_Update(&hash, &st.st_ino, sizeof(st.st_ino));
        ok = visit(fd, st.st_dev, 0, &hash) && CC_SHA256_Final(result, &hash);
    }
    return !close(fd) && ok;
}
