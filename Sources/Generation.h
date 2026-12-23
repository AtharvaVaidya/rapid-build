#include <stdint.h>
#include <time.h>

int source_ignored(const char *name);
int source_generation(const char *root, uint8_t result[32], struct timespec *latest);
int package_generation(const char *root, uint8_t result[32]);
