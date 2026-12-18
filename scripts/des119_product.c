/* Linux/glibc x86_64, KeyGoTech micArrSDK 1.1.119 only.
 * On this H2 a scan opens the right ttyACM uevent and then tries "/product".
 * Pair only these two consecutive reads in the same thread. Never invent a
 * descriptor, touch sysfs, change a device ID, or affect other processes. */
#define _GNU_SOURCE
#include <stdio.h>
#include <string.h>

static _Thread_local char product[96];

FILE *fopen(const char *path, const char *mode) {
    const char prefix[] = "/sys/class/tty/ttyACM";
    const char suffix[] = "/device/uevent";
    int reading = !strcmp(mode, "r") || !strcmp(mode, "rb");
    if (reading && product[0] && !strcmp(path, "/product")) {
        FILE *fp = fopen64(product, mode);
        product[0] = '\0';
        return fp;
    }
    product[0] = '\0';
    FILE *fp = fopen64(path, mode);
    if (fp && reading && !strncmp(path, prefix, sizeof(prefix)-1)) {
        const char *index = path + sizeof(prefix)-1;
        size_t n = strspn(index, "0123456789");
        if (n && n <= 6 && !strcmp(index+n, suffix))
            snprintf(product, sizeof(product), "%s%.*s/device/../product", prefix, (int)n, index);
    }
    return fp;
}
