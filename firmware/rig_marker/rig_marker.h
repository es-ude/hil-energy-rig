/* rig_marker -- talk to the ODT energy rig from firmware (INTERFACE-419.md).
 *
 * Eight channels on the PPK2 logic port, D0..D7 = GPIO pin_d0 .. pin_d0+7
 * (GP2..GP9 on the rig), plus three UART records:
 *   boot,<name>,chip=<c>,sys_clk_khz=<n>,dwt_cyccnt=<yes|no>
 *   spec,steps_per_window=<N>,batch=<B>,config=<id>,chan=D<n>:<name>|...[,<extra_spec>]
 *   win,<nr>,<steps>,<us>,<cyc>,fwd_cyc=<n>,bwd_cyc=<n>,opt_cyc=<n>,epoch=<e>,step=<s>,loss=<f>[,<extra>]
 * An invalid channel config gives "err,chan,<reason>" instead of the spec line
 * (reasons: pin_d0, range, dup, name, long); the host then refuses the job.
 *
 * All eight channels are the same: window, phases and the caller's own
 * channels (chan_names) all go through one masked register write, so any
 * channel can take any role. rig_init claims all eight GPIOs, low.
 *
 * The library guarantees: UART only outside windows (D0 low before the win
 * line is written), LED off after boot, one wire per phase.
 * The caller guarantees: no peripheral switching inside a window, phases of
 * at least ~500 us, N identical steps per window, begin/end calls properly
 * paired and not nested. */
#ifndef RIG_MARKER_H
#define RIG_MARKER_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum { RIG_FORWARD = 0, RIG_BACKWARD = 1, RIG_OPTIM = 2 } rig_phase_t;

#if defined(PICO_RP2350)
#define RIG_DEFAULT_SYS_CLK_KHZ 150000u
#elif defined(PICO_RP2040)
#define RIG_DEFAULT_SYS_CLK_KHZ 125000u
#else
#define RIG_DEFAULT_SYS_CLK_KHZ 0u          /* host: no clock to set */
#endif

typedef struct {
    const char *name;        /* boot line: firmware name */
    const char *config_id;   /* spec line: "har_float32", "rig_selftest", ... */
    const char *extra_boot;  /* optional "key=value,..." appended to the boot line, or NULL */
    const char *extra_spec;  /* optional "key=value,..." inserted into the spec line, or NULL */
    uint32_t    sys_clk_khz; /* rig_init calls set_sys_clock_khz(sys_clk_khz, true) if != 0 */
    uint8_t     pin_d0;      /* GPIO of D0; Dn is pin_d0 + n; 2..22 (GP0/1 = UART, D7 <= GP29) */
    uint8_t     d_window, d_forward, d_backward, d_optim;          /* PPK2 logic channels */
    const char *chan_names[8]; /* further channels, NULL = unnamed; [A-Za-z][A-Za-z0-9_-]{0,15} */
    uint16_t    steps_per_window;
    uint16_t    batch;       /* forward/backward passes per optimizer step; 1 for the selftest */
} rig_config_t;

/* Designated initializers: C (any of C99/C11) or C++20 and later. A C++17
 * caller has to fill rig_config_t field by field instead. */
#define RIG_CONFIG_DEFAULTS { \
    .name = "rig", .config_id = "unknown", .extra_boot = 0, .extra_spec = 0, \
    .sys_clk_khz = RIG_DEFAULT_SYS_CLK_KHZ, \
    .pin_d0 = 2, \
    .d_window = 0, .d_forward = 1, .d_backward = 2, .d_optim = 3, .chan_names = {0}, \
    .steps_per_window = 1, .batch = 1 }

void rig_init(const rig_config_t *cfg);
void rig_window_begin(void);
void rig_window_end(float loss);        /* NAN when the firmware has no loss */
/* Same, plus optional "key=value,..." appended after loss= (NULL or "" for
 * none). Convention for accuracy: "acc=<hits>/<n>" over the window's samples;
 * the host turns it into acc_first/acc_last in meta.toml. Rules for extra:
 * at most 80 bytes (the record buffer holds 256, the fixed part of the win
 * line up to ~165 -- a longer extra gets cut at a field boundary), no CR/LF,
 * and none of the fixed keys (loss, epoch, step, *_cyc: the last one wins on
 * the host). */
void rig_window_end_ex(float loss, const char *extra);
void rig_phase_begin(rig_phase_t p);
void rig_phase_end(rig_phase_t p);
void rig_set_epoch(uint32_t epoch, uint32_t step);
/* Any channel, any time: one channel, or several in ONE register write (they
 * switch in the same clock cycle). Channels > 7 are ignored. Main loop only:
 * on the RP2040 the write is a read-modify-write of GPIO_OUT, not safe
 * against an ISR or the other core touching the same pins. */
void rig_chan_set(uint8_t ch, int level);
void rig_chan_put(uint8_t mask, uint8_t value);
const char *rig_chip_name(void);        /* "rp2350" | "rp2040" | "host" */

#ifdef __cplusplus
}
#endif
#endif /* RIG_MARKER_H */
