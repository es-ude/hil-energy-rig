/* Host backend: markers are no-ops, records go to stdout. Exists so
 * base-project examples run under HOST-Debug; the rig never sees it. */
#define _POSIX_C_SOURCE 200809L   /* -std=c11 hides clock_gettime otherwise */

#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#include "rig_hw.h"

void rig_hw_init(const rig_config_t *cfg) { (void)cfg; }
/* RIG_HOST_TRACE set: every channel write as "chan,<mask>,<value>,<level>"
 * (hex), so tests can see that each marker is one masked write. */
static uint8_t g_level;

void rig_hw_chan_init(uint8_t pin_d0) { (void)pin_d0; g_level = 0; }

void rig_hw_chan_put(uint8_t mask, uint8_t value) {
    g_level = (uint8_t)((g_level & ~mask) | (value & mask));
    if (getenv("RIG_HOST_TRACE")) {
        printf("chan,%02x,%02x,%02x\r\n", mask, value & mask, g_level);
        fflush(stdout);
    }
}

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
