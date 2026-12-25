// A local reuse hint for a previously hashed package mirror. A missing attribute,
// a writable mapping, a foreign mount or an unfamiliar file type forces a full read.
#include "Generation.h"
#include <CommonCrypto/CommonDigest.h>
#include <dispatch/dispatch.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <stdatomic.h>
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

// The limit on outstanding tasks is independent of the directory layout.
// Fall back to a full read for pathological trees and on any resource failure.
enum { pendingLimit = 14, directoryLimit = 262144, depthLimit = 128 };

typedef struct {
    dispatch_group_t group;
    dev_t volume;
    int source;
    atomic_int slots;
    atomic_uint directories;
} Pool;

typedef struct Node {
    Pool *pool;
    int fd, valid;
    unsigned depth, count;
    struct timespec latest;
    uint8_t digest[CC_SHA256_DIGEST_LENGTH];
    struct Node *child, *next;
} Node;

int source_ignored(const char *name) {
    return !strcmp(name, ".git") || !strcmp(name, ".build") || !strcmp(name, ".swiftpm") ||
           !strcmp(name, "xcuserdata") || !strcmp(name, ".DS_Store");
}

static void observe(struct timespec *latest, struct timespec changed) {
    if (changed.tv_sec > latest->tv_sec ||
        (changed.tv_sec == latest->tv_sec && changed.tv_nsec > latest->tv_nsec)) {
        *latest = changed;
    }
}

static int visit(Node *parent);

static void scan(Node *node) {
    node->valid = visit(node);
    if (close(node->fd)) node->valid = 0;
}

static void worker(void *context) {
    Node *node = context;
    scan(node);
    atomic_fetch_add_explicit(&node->pool->slots, 1, memory_order_relaxed);
}

// Only the parent writes its child list. A worker never waits for other workers,
// even if every slot is busy. Its file descriptor is independent of the parent's.
static Node *start_child(Node *parent, const char *name) {
    Pool *pool = parent->pool;
    if (atomic_fetch_add_explicit(&pool->directories, 1, memory_order_relaxed) >= directoryLimit) return NULL;
    Node *node = calloc(1, sizeof(*node));
    if (!node) return NULL;
    node->pool = pool;
    node->depth = parent->depth + 1;
    node->fd = openat(parent->fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (node->fd < 0) {
        free(node);
        return NULL;
    }
    if (atomic_fetch_sub_explicit(&pool->slots, 1, memory_order_relaxed) > 0) {
        dispatch_queue_t queue = dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0);
        dispatch_group_async_f(pool->group, queue, node, worker);
    } else {
        atomic_fetch_add_explicit(&pool->slots, 1, memory_order_relaxed);
        scan(node);
    }
    return node;
}

static int visit(Node *parent) {
    int fd = parent->fd;
    unsigned depth = parent->depth;
    dev_t volume = parent->pool->volume;
    int source = parent->pool->source;
    if (depth > depthLimit) return 0;
    Node **tail = &parent->child;
    CC_SHA256_CTX hash;
    CC_SHA256_Init(&hash);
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
            if (source == 1 && source_ignored(name)) continue;
            if (source == 1 && row->type == VREG) observe(&parent->latest, row->changed);
            if (source == 0 && depth == 0 && strcmp(name, "checkouts") && strcmp(name, "artifacts")) continue;
            if (source == 0 && depth == 0 && row->type != VDIR) goto invalid;
            CC_SHA256_Update(&hash, &depth, sizeof(depth));
            CC_SHA256_Update(&hash, name, (CC_LONG)length);
            CC_SHA256_Update(&hash, &row->device, (CC_LONG)(fixed - offsetof(Entry, device)));
            if (row->type == VDIR) {
                Node *node = start_child(parent, name);
                if (!node) goto invalid;
                *tail = node;
                tail = &node->next;
                parent->count++;
            } else if (row->type == VLNK) {
                char target[PATH_MAX];
                ssize_t n = readlinkat(fd, name, target, sizeof(target));
                if (n <= 0 || (size_t)n >= sizeof(target)) goto invalid;
                target[n] = 0;
                CC_SHA256_Update(&hash, target, (CC_LONG)n + 1);
            } else if (row->type != VREG) {
                goto invalid;
            }
        }
    }
    ok = CC_SHA256_Final(parent->digest, &hash);
    goto end;
invalid:
    ok = 0;
end:
    free(bytes);
    return ok;
}

// Fold in directory order after the group drains. Child counts make the tree
// unambiguous even when several directory names or contents are identical.
static int finish(Node *node, CC_SHA256_CTX *hash) {
    int ok = node->valid;
    CC_SHA256_Update(hash, node->digest, sizeof(node->digest));
    CC_SHA256_Update(hash, &node->count, sizeof(node->count));
    Node *child = node->child;
    while (child) {
        Node *next = child->next;
        if (!finish(child, hash)) ok = 0;
        if (node->pool->source == 1) observe(&node->latest, child->latest);
        free(child);
        child = next;
    }
    return ok;
}

static int tree_generation(const char *root, int mode, uint8_t result[32], struct timespec *latest) {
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
        Pool pool = {
            .group = dispatch_group_create(), .volume = st.st_dev,
            .source = mode, .slots = pendingLimit, .directories = 0
        };
        Node node = {.pool = &pool, .fd = fd};
        node.valid = visit(&node);
        dispatch_group_wait(pool.group, DISPATCH_TIME_FOREVER);
        dispatch_release(pool.group);
        ok = finish(&node, &hash) && CC_SHA256_Final(result, &hash);
        if (ok && latest) observe(latest, node.latest);
    }
    return !close(fd) && ok;
}

int package_generation(const char *root, uint8_t result[32]) {
    return tree_generation(root, 0, result, NULL);
}

int source_generation(const char *root, uint8_t result[32], struct timespec *latest) {
    return latest && tree_generation(root, 1, result, latest);
}

int output_generation(const char *root, uint8_t result[32]) {
    return tree_generation(root, 2, result, NULL);
}

int confine_restore(const char *profile) {
    void *library = dlopen("/usr/lib/libsandbox.1.dylib", RTLD_NOW | RTLD_LOCAL);
    if (!library) return 0;
    int (*initialize)(const char *, uint64_t, char **) = dlsym(library, "sandbox_init");
    int ok = initialize && initialize(profile, 0, NULL) == 0;
    dlclose(library);
    return ok;
}
