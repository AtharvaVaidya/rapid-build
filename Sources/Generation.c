// A local reuse hint for a previously hashed package mirror. A missing attribute,
// a writable mapping, a foreign mount or an unfamiliar file type forces a full read.
#include "Generation.h"
#include <CommonCrypto/CommonDigest.h>
#include <dispatch/dispatch.h>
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

static int visit(int, dev_t, unsigned, int, CC_SHA256_CTX *);

int source_ignored(const char *name) {
    return !strcmp(name, ".git") || !strcmp(name, ".build") || !strcmp(name, ".swiftpm") ||
           !strcmp(name, "xcuserdata") || !strcmp(name, ".DS_Store");
}

typedef struct {
    const char *name;
    uint8_t digest[CC_SHA256_DIGEST_LENGTH];
    int valid;
} Branch;

typedef struct {
    int parent;
    dev_t volume;
    unsigned depth;
    int source;
    Branch *children;
} Batch;

static void scan_branch(void *context, size_t index) {
    Batch *batch = context;
    Branch *branch = &batch->children[index];
    branch->valid = 0;
    int child = openat(batch->parent, branch->name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (child < 0) return;
    CC_SHA256_CTX digest;
    CC_SHA256_Init(&digest);
    int accepted = visit(child, batch->volume, batch->depth + 1, batch->source, &digest);
    if (!close(child) && accepted) branch->valid = CC_SHA256_Final(branch->digest, &digest);
}

static int hash_branches(Batch *batch, size_t count, CC_SHA256_CTX *hash) {
    if (count == 0) return 1;
    dispatch_apply_f(count, DISPATCH_APPLY_AUTO, batch, scan_branch);
    for (size_t i = 0; i < count; i++) {
        if (!batch->children[i].valid) return 0;
        CC_SHA256_Update(hash, batch->children[i].digest, CC_SHA256_DIGEST_LENGTH);
    }
    return 1;
}

static int visit(int fd, dev_t volume, unsigned depth, int source, CC_SHA256_CTX *hash) {
    if (depth > 128) return 0;
    struct attrlist list = {
        .bitmapcount = ATTR_BIT_MAP_COUNT, .commonattr = fields, .fileattr = ATTR_FILE_DATALENGTH
    };
    enum { capacity = 32 * 1024 };
    char *bytes = malloc(capacity);
    if (!bytes) return 0;
    int ok = 1;
    // Visit the subtrees in each checkout or artifact concurrently. Fold their digests in
    // directory order, independent of worker completion order and buffer boundaries.
    enum { width = 64 };
    const int parallel = depth == 2;
    Branch *branches = parallel ? malloc(width * sizeof(Branch)) : NULL;
    if (parallel && !branches) { free(bytes); return 0; }
    Batch batch = {fd, volume, depth, source, branches};
    CC_SHA256_CTX children;
    if (parallel) CC_SHA256_Init(&children);
    for (;;) {
        int count = getattrlistbulk(fd, &list, bytes, capacity, FSOPT_PACK_INVAL_ATTRS | FSOPT_ATTR_CMN_EXTENDED);
        if (count < 0) goto invalid;
        if (!count) break;
        size_t position = 0, used = 0;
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
            if (source && source_ignored(name)) continue;
            if (!source && depth == 0 && strcmp(name, "checkouts") && strcmp(name, "artifacts")) continue;
            if (!source && depth == 0 && row->type != VDIR) goto invalid;
            CC_SHA256_Update(hash, &depth, sizeof(depth));
            CC_SHA256_Update(hash, name, (CC_LONG)length);
            CC_SHA256_Update(hash, &row->device, (CC_LONG)(fixed - offsetof(Entry, device)));
            if (row->type == VDIR) {
                if (parallel) {
                    branches[used++].name = name;
                    if (used == width) {
                        if (!hash_branches(&batch, used, &children)) goto invalid;
                        used = 0;
                    }
                    continue;
                }
                int child = openat(fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
                if (child < 0) goto invalid;
                int accepted = visit(child, volume, depth + 1, source, hash);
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
        if (!hash_branches(&batch, used, &children)) goto invalid;
    }
    if (parallel) {
        uint8_t digest[CC_SHA256_DIGEST_LENGTH];
        CC_SHA256_Final(digest, &children);
        CC_SHA256_Update(hash, digest, sizeof(digest));
    }
    goto end;
invalid:
    ok = 0;
end:
    free(branches);
    free(bytes);
    return ok;
}

static int generation(const char *root, int source, uint8_t result[32]) {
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
        ok = visit(fd, st.st_dev, 0, source, &hash) && CC_SHA256_Final(result, &hash);
    }
    return !close(fd) && ok;
}

int package_generation(const char *root, uint8_t result[32]) {
    return generation(root, 0, result);
}

int source_generation(const char *root, uint8_t result[32]) {
    return generation(root, 1, result);
}
