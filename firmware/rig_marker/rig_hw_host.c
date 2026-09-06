/* Host backend: markers are no-ops, records go to stdout. Exists so
 * base-project examples run under HOST-Debug; the rig never sees it. */
#define _POSIX_C_SOURCE 200809L   /* -std=c11 hides clock_gettime otherwise */

#include <stdio.h>
#include <time.h>

#include "rig_hw.h"

void rig_hw_init(const rig_config_t *cfg) { (void)cfg; }
void rig_hw_gpio(uint8_t pin, int level) { (void)pin; (void)level; }

uint64_t rig_hw_now_us(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000u + (uint64_t)ts.tv_nsec / 1000u;
}

uint32_t rig_hw_cycles(void) { return 0; }
int rig_hw_dwt_available(void) { return 0; }
uint32_t rig_hw_sys_clk_khz(void) { return 0; }
const char *rig_hw_chip_name(void) { return "host"; }

void rig_hw_uart_write(const char *buf, size_t n) {
    fwrite(buf, 1, n, stdout);
    fflush(stdout);
}
