/* Host backend: signals are no-ops, records go to stdout. Exists so
 * application code runs on the host and tests can check the exact bytes;
 * the rig never sees it. */
#include <stdio.h>
#include <stdlib.h>

#include "rig_hw.h"

/* RIG_HOST_TRACE set: GPIO setup as "sig_init,<pin_d0>,<mask>" and every
 * signal write as "sig,<mask>,<value>,<level>" (hex), so tests can see which
 * pins are configured and that each call is one masked write. */
static uint8_t g_level;

void rig_hw_init(const rig_config_t *cfg) { (void)cfg; }

void rig_hw_signal_init(uint8_t pin_d0, uint8_t mask) {
    g_level = 0;
    if (getenv("RIG_HOST_TRACE")) {
        printf("sig_init,%u,%02x\r\n", (unsigned)pin_d0, mask);
        fflush(stdout);
    }
}

void rig_hw_signal_put(uint8_t mask, uint8_t value) {
    g_level = (uint8_t)((g_level & ~mask) | (value & mask));
    if (getenv("RIG_HOST_TRACE")) {
        printf("sig,%02x,%02x,%02x\r\n", mask, value & mask, g_level);
        fflush(stdout);
    }
}

int rig_hw_dwt_available(void) { return 0; }
uint32_t rig_hw_sys_clk_khz(void) { return 0; }
const char *rig_hw_chip_name(void) { return "host"; }

void rig_hw_uart_write(const char *buf, size_t n) {
    fwrite(buf, 1, n, stdout);
    fflush(stdout);
}
