// The driver starts this process for each requested job. Reuse a completed
// primary only when the full argument vector agrees, including input order.
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

static int path_with_suffix(char *result, const char *path, const char *suffix) {
    int n = snprintf(result, PATH_MAX, "%s%s", path, suffix);
    return n > 0 && n < PATH_MAX;
}

static int regular(const char *path) {
    struct stat info;
    return !lstat(path, &info) && S_ISREG(info.st_mode) && info.st_nlink == 1 && info.st_size > 0;
}

static int matches(const char *path, char **argv) {
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW);
    if (fd < 0) return 0;
    struct stat info;
    if (fstat(fd, &info) || !S_ISREG(info.st_mode) || info.st_nlink != 1 || flock(fd, LOCK_SH)) {
        close(fd);
        return 0;
    }
    FILE *record = fdopen(fd, "rb");
    if (!record) {
        close(fd);
        return 0;
    }
    int ok = 1;
    for (; *argv && ok; ++argv) {
        const unsigned char *s = (const unsigned char *)*argv;
        do {
            if (fgetc(record) != *s) {
                ok = 0;
                break;
            }
        } while (*s++);
    }
    // The producer holds the exclusive lock until both outputs are closed.
    ok = ok && fgetc(record) == 1 && fgetc(record) == EOF && !ferror(record);
    fclose(record);
    return ok;
}

static int accept(char **argv, const char *out, const char *deps) {
    char claim[PATH_MAX], used[PATH_MAX], object[PATH_MAX], references[PATH_MAX];
    if (!path_with_suffix(claim, out, ".claim") || !matches(claim, argv) ||
        !path_with_suffix(used, out, ".used") ||
        !path_with_suffix(object, out, ".provisional") ||
        !path_with_suffix(references, deps, ".provisional") ||
        !regular(object) || !regular(references)) return 0;

    // Once replacement begins, any failure must abort this private transaction.
    if (rename(references, deps) || rename(object, out) || rename(claim, used)) {
        perror("Cannot install compiler output");
        return -1;
    }
    return 1;
}

// Keep the complete physical request. The caller checks the ordered inputs,
// co-primary set and outputs against the clean invocation after the job exits.
static int record_job(int argc, char **argv, int flag, const char *dir) {
    char path[PATH_MAX];
    if (!path_with_suffix(path, dir, "/request.XXXXXX")) return 0;
    int fd = mkstemp(path);
    if (fd < 0) return 0;
    FILE *record = fdopen(fd, "wb");
    if (!record) {
        close(fd);
        return 0;
    }
    int ok = 1;
    for (int i = 0; i < argc && ok; ++i) {
        size_t len = strlen(argv[i]) + 1;
        ok = fwrite(argv[i], 1, len, record) == len;
    }
    if (fclose(record) || !ok) return 0;
    memmove(argv + flag, argv + flag + 1, (size_t)(argc - flag) * sizeof(*argv));
    return 1;
}

// Keep real paths in the driver's dependency graph. Only the frontend sees
// the overlay names, so file literals and serialized modules agree.
static int remap(int argc, char **argv, int flag, const char *path, int expected) {
    if (flag + 2 >= argc || strcmp(argv[flag + 1], "-vfsoverlay") || !regular(argv[flag + 2]))
        return 0;
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW);
    if (fd < 0) return 0;
    struct stat info;
    if (fstat(fd, &info) || !S_ISREG(info.st_mode) || info.st_nlink != 1 ||
        info.st_size <= 0 || info.st_size > 2 * ARG_MAX) {
        close(fd);
        return 0;
    }
    FILE *file = fdopen(fd, "rb");
    if (!file) {
        close(fd);
        return 0;
    }
    int i = 3, primary = 0, count = 0;
    char *source = NULL;
    size_t size = 0;
    while (i < flag) {
        if (!strcmp(argv[i], "-primary-file")) {
            if (++primary > expected || ++i == flag || argv[i][0] == '-') {
                count = 0;
                break;
            }
        }
        if (argv[i][0] == '-') break;
        ssize_t n = getdelim(&source, &size, 0, file);
        if (n <= 1 || source[n - 1] || strcmp(source, argv[i])) break;
        char *alias = NULL;
        size_t capacity = 0;
        n = getdelim(&alias, &capacity, 0, file);
        if (n <= 3 || alias[n - 1] || strncmp(alias, "/^", 2)) break;
        argv[i++] = alias;
        ++count;
    }
    // Reject response files, reordered sources and partial records. Do not
    // pass a physical filename through if the driver's job format changes.
    int ok = count && primary == expected && i < flag && !strcmp(argv[i], "-emit-reference-dependencies-path")
             && fgetc(file) == EOF && !ferror(file);
    free(source);
    fclose(file);
    if (!ok) return 0;
    memmove(argv + flag, argv + flag + 1, (size_t)(argc - flag) * sizeof(*argv));
    return 1;
}

int main(int argc, char **argv) {
    const char *tool = getenv("SWIFT_DRIVER_SWIFT_FRONTEND_EXEC");
    if (!tool || tool[0] != '/' || argc < 2) return 2;
    argv[0] = (char *)tool;
    char **launch = argv;
    if (argc > 3 && !strcmp(argv[1], "-frontend") && !strcmp(argv[2], "-c")) {
        const char *out = NULL, *deps = NULL;
        static const char prefix[] = "-rapid-source-map=";
        static const char batch[] = "-rapid-job-records=";
        int primaries = 0, isolated = 0, map = 0, trace = 0;
        for (int i = 3; i < argc; i++) {
            if (!strcmp(argv[i], "-o") && i + 1 < argc) out = argv[++i];
            else if (!strcmp(argv[i], "-emit-reference-dependencies-path") && i + 1 < argc) deps = argv[++i];
            else if (!strcmp(argv[i], "-primary-file")) primaries++;
            else if (!strcmp(argv[i], "-disable-incremental-llvm-codegen")) isolated++;
            else if (!strncmp(argv[i], batch, sizeof(batch) - 1)) {
                if (trace) return 2;
                trace = i;
            } else if (!strncmp(argv[i], prefix, sizeof(prefix) - 1)) {
                if (map) return 2;
                map = i;
            }
        }
        if (trace) {
            if (!out || !deps || !primaries || isolated != 1 ||
                !record_job(argc, argv, trace, argv[trace] + sizeof(batch) - 1)) {
                fprintf(stderr, "Cannot record incremental job\n");
                return 2;
            }
            --argc;
            if (map > trace) --map;
        }
        if (map) {
            launch = calloc((size_t)argc + 1, sizeof(*launch));
            if (!launch) return 2;
            memcpy(launch, argv, (size_t)argc * sizeof(*argv));
            if (!out || !deps || !primaries || (!trace && primaries != 1) ||
                !remap(argc, launch, map, argv[map] + sizeof(prefix) - 1, primaries)) {
                fprintf(stderr, "Cannot verify source order for incremental compilation\n");
                return 2;
            }
        }
        if (!trace && out && deps && primaries == 1 && isolated == 1) {
            int result = accept(argv, out, deps);
            if (result != 0) return result < 0;
        }
    }
    execv(tool, launch);
    perror("Cannot start compiler");
    return 1;
}
