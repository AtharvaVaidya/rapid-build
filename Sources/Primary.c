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

int main(int argc, char **argv) {
    const char *tool = getenv("SWIFT_DRIVER_SWIFT_FRONTEND_EXEC");
    if (!tool || tool[0] != '/' || argc < 2) return 2;
    argv[0] = (char *)tool;
    if (argc > 3 && !strcmp(argv[1], "-frontend") && !strcmp(argv[2], "-c")) {
        const char *out = NULL, *deps = NULL;
        int primaries = 0, isolated = 0;
        for (int i = 3; i < argc; i++) {
            if (!strcmp(argv[i], "-o") && i + 1 < argc) out = argv[++i];
            else if (!strcmp(argv[i], "-emit-reference-dependencies-path") && i + 1 < argc) deps = argv[++i];
            else if (!strcmp(argv[i], "-primary-file")) primaries++;
            else if (!strcmp(argv[i], "-disable-incremental-llvm-codegen")) isolated++;
        }
        if (out && deps && primaries == 1 && isolated == 1) {
            int result = accept(argv, out, deps);
            if (result != 0) return result < 0;
        }
    }
    execv(tool, argv);
    perror("Cannot start compiler");
    return 1;
}
