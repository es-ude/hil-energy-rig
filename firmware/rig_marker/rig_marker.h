/* rig_marker -- talk to the HIL energy rig from firmware (INTERFACE.md).
 *
 * Eight equal signals on the PPK2 logic port: signal n = GPIO pin_d0 + n =
 * PPK2 Dn (GP2..GP9 on the rig). cfg.signals says which ones the firmware
 * drives (bit n = signal n); only those GPIOs are configured and written, so
 * pins the application uses otherwise are never touched.
 *
 * UART records, each sent as "\r\n<record>\r\n". The leading CRLF ends any
 * partial line before it (a printf without newline, a line cut by the SWD
 * halt, a garbage byte at power-on), so a record always stands on its own:
 *   boot,<name>,chip=<c>,sys_clk_khz=<n>,dwt_cyccnt=<yes|no>[,<extra_boot>]
 *   spec,config=<id>,signals=<n>|<n>|...[,<extra_spec>]    (signals=none: none driven)
 *   err,signals,<reason>      instead of spec; the host then refuses the job
 *   !rig,start                rig_measure_start(): the host starts measuring
 *   !rig,end                  rig_measure_end(): the host ends the measurement
 * Lines starting with "!rig," are reserved for this library.
 *
 * err reasons: "pin_d0" (outside 2..22: GP0/GP1 are the UART, signal 7 must
 * not lie past GP29) and "long" (config_id too long for the fixed part of the
 * spec line). "range" is not emitted: signals is an 8-bit mask, so no signal
 * number can be out of range.
 *
 * UART costs current: call rig_measure_start() before the measured work and
 * rig_measure_end() after it, and do not print during the span when its
 * energy matters. The host cuts the span at the UART receive time (a few ms,
 * INTERFACE.md); for a sample-exact span drive one of your own signals at
 * start and end and evaluate its edges. */
#ifndef RIG_MARKER_H
#define RIG_MARKER_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#if defined(PICO_RP2350)
#define RIG_DEFAULT_SYS_CLK_KHZ 150000u
#elif defined(PICO_RP2040)
#define RIG_DEFAULT_SYS_CLK_KHZ 125000u
#else
#define RIG_DEFAULT_SYS_CLK_KHZ 0u          /* host: no clock to set */
#endif

typedef struct {
    const char *name;        /* boot line: firmware name */
    const char *config_id;   /* spec line: "my_benchmark", "rig_selftest", ... */
    /* extra_boot / extra_spec: optional "key=value,..." appended to the boot /
     * spec line, or NULL. No CR/LF, no key the library emits itself (chip,
     * sys_clk_khz, dwt_cyccnt / config, signals) and no key twice: the host
     * refuses a banner with a duplicate key. */
    const char *extra_boot;
    const char *extra_spec;
    uint32_t    sys_clk_khz; /* rig_init calls set_sys_clock_khz(sys_clk_khz, true) if != 0 */
    uint8_t     pin_d0;      /* signal n = GPIO pin_d0 + n = PPK2 Dn; 2..22 */
    uint8_t     signals;     /* bit n: firmware drives signal n; default 0xFF */
} rig_config_t;

/* Designated initializers: C (any of C99/C11) or C++20 and later. A C++17
 * caller has to fill rig_config_t field by field instead. */
#define RIG_CONFIG_DEFAULTS { \
    .name = "rig", .config_id = "unknown", .extra_boot = 0, .extra_spec = 0, \
    .sys_clk_khz = RIG_DEFAULT_SYS_CLK_KHZ, .pin_d0 = 2, .signals = 0xFF }

/* Clock, UART, boot + spec lines (or err), driven GPIOs output low. */
void rig_init(const rig_config_t *cfg);
/* One signal, or several in ONE register write (they switch in the same
 * clock cycle). Signals > 7 and signals outside cfg.signals are ignored.
 * Main loop only: on the RP2040 the write is a read-modify-write of GPIO_OUT,
 * not safe against an ISR or the other core touching the same pins. */
void rig_signal_set(uint8_t n, int level);
void rig_signal_put(uint8_t mask, uint8_t value);
/* "\r\n!rig,start\r\n", once; later calls emit nothing. */
void rig_measure_start(void);
/* "\r\n!rig,end\r\n", once and only after rig_measure_start(); else nothing.
 * Boot-mode firmware (start = "boot") still calls rig_measure_start() first:
 * the host ignores that start, but without it no end is sent. */
void rig_measure_end(void);
const char *rig_chip_name(void);        /* "rp2350" | "rp2040" | "host" */

#ifdef __cplusplus
}
#endif
#endif /* RIG_MARKER_H */
