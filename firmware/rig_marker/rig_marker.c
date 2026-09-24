#include "rig_marker.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "rig_hw.h"

static rig_config_t g_cfg;
static uint8_t  g_d[3];            /* logic channel per phase */
static uint32_t g_window_nr;
static uint64_t g_t0_us;
static uint32_t g_c0, g_phase_c0[3], g_phase_cyc[3];
static uint32_t g_epoch, g_step;
static int      g_chan_ok;         /* channel map valid: only then are GPIOs driven */

/* 256, not 192: the spec line is the longest record -- steps/batch/config plus
 * the ~51-byte chan= list of the four markers (more with chan_names) plus the
 * caller's extra_spec. A real config
 * ("har_float32" with phase times, lr, hidden, seed) left barely 78 bytes of
 * headroom at 192; 256 gives ~142.
 *
 * snprintf reports the length that WOULD have been needed; clamp before the
 * write or the UART streams memory garbage into the measurement log. On
 * truncation the format's own "\r\n" is what gets cut, so write it back
 * unconditionally: a cut record must stay a SHORT line the host parser
 * rejects, never one that swallows the next record. The cut goes back to the
 * last ',' so the line ends after a COMPLETE field: "acc=61/64" cut to
 * "acc=6" would read as a number, not as damage. */
#define EMIT_MAX 255              /* longest record, CRLF included */
#define SPEC_FIXED "spec,steps_per_window=%u,batch=%u,config=%s,chan=%s"
#define SPEC_ARGS(cfg, chan) (unsigned)(cfg)->steps_per_window, (unsigned)(cfg)->batch, \
                             (cfg)->config_id, (chan)

static void emit(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void emit(const char *fmt, ...) {
    static char buf[256];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    if (n < 0) return;
    if (n > (int)sizeof buf - 1) {
        size_t len = sizeof buf - 1;
        while (len > 0 && buf[len - 1] != ',') len--;
        if (len > 0) len--;                      /* drop the ',' too */
        rig_hw_uart_write(buf, len);
        rig_hw_uart_write("\r\n", 2);
        return;
    }
    rig_hw_uart_write(buf, (size_t)n);
}

const char *rig_chip_name(void) { return rig_hw_chip_name(); }

/* [A-Za-z][A-Za-z0-9_-]{0,15}: names end up in CSV files on the host. */
static int name_ok(const char *n) {
    size_t len = strlen(n);
    if (len < 1 || len > 16) return 0;
    if (!((n[0] >= 'A' && n[0] <= 'Z') || (n[0] >= 'a' && n[0] <= 'z'))) return 0;
    for (size_t i = 1; i < len; i++) {
        char c = n[i];
        if (!((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
              (c >= '0' && c <= '9') || c == '_' || c == '-')) return 0;
    }
    return 1;
}

/* Channel map from the four markers plus chan_names; NULL or the reason. */
static const char *channel_map(const rig_config_t *cfg, const char *names[8]) {
    const uint8_t d[4] = { cfg->d_window, cfg->d_forward, cfg->d_backward, cfg->d_optim };
    static const char *const role[4] = { "window", "forward", "backward", "optim" };
    /* GP0/GP1 are the UART; D7 must not lie past GP29. */
    if (cfg->pin_d0 < 2 || cfg->pin_d0 > 22) return "pin_d0";
    for (int n = 0; n < 8; n++) names[n] = 0;
    for (int i = 0; i < 4; i++) {
        if (d[i] > 7) return "range";
        if (names[d[i]]) return "dup";
        names[d[i]] = role[i];
    }
    for (int n = 0; n < 8; n++) {
        const char *c = cfg->chan_names[n];
        if (!c) continue;
        if (names[n]) return "dup";                 /* channel taken by a marker */
        if (!name_ok(c)) return "name";
        for (int m = 0; m < 8; m++)
            if (names[m] && strcmp(names[m], c) == 0) return "dup";
        names[n] = c;
    }
    return 0;
}

void rig_init(const rig_config_t *cfg) {
    const char *names[8];
    g_cfg = *cfg;
    g_d[RIG_FORWARD] = cfg->d_forward;
    g_d[RIG_BACKWARD] = cfg->d_backward;
    g_d[RIG_OPTIM] = cfg->d_optim;
    g_window_nr = 0;
    g_epoch = g_step = 0;
    const char *bad = channel_map(cfg, names);
    char chan[8 * 20];
    size_t len = 0;
    for (int n = 0; !bad && n < 8; n++) {
        if (!names[n]) continue;
        int k = snprintf(chan + len, sizeof chan - len, "%sD%d:%s", len ? "|" : "", n, names[n]);
        if (k > 0) len += (size_t)k;
    }
    /* The fixed part of the spec line must fit the record buffer whole: a cut
     * falls back to the last ',' and would drop the channel map (a long
     * config_id). extra_spec may be cut, it comes after chan=. */
    if (!bad && snprintf(NULL, 0, SPEC_FIXED "\r\n", SPEC_ARGS(cfg, chan)) > EMIT_MAX)
        bad = "long";
    rig_hw_init(cfg);
    g_chan_ok = !bad;
    if (g_chan_ok)
        rig_hw_chan_init(cfg->pin_d0);
    emit("boot,%s,chip=%s,sys_clk_khz=%lu,dwt_cyccnt=%s%s%s\r\n",
         cfg->name, rig_hw_chip_name(), (unsigned long)rig_hw_sys_clk_khz(),
         rig_hw_dwt_available() ? "yes" : "no",
         cfg->extra_boot ? "," : "", cfg->extra_boot ? cfg->extra_boot : "");
    if (bad) {                    /* no spec line: the host refuses the job, and
                                   * the pins stay untouched (pin_d0 may be wrong) */
        emit("err,chan,%s\r\n", bad);
        return;
    }
    /* chan= before extra_spec: a spec line cut for length loses the caller's
     * extras, never the channel map the host core relies on. */
    emit(SPEC_FIXED "%s%s\r\n", SPEC_ARGS(cfg, chan),
         cfg->extra_spec ? "," : "", cfg->extra_spec ? cfg->extra_spec : "");
}

void rig_chan_put(uint8_t mask, uint8_t value) {
    if (g_chan_ok) rig_hw_chan_put(mask, value);
}

void rig_chan_set(uint8_t ch, int level) {
    if (ch > 7) return;
    uint8_t bit = (uint8_t)(1u << ch);
    rig_chan_put(bit, level ? bit : 0);
}

void rig_set_epoch(uint32_t epoch, uint32_t step) { g_epoch = epoch; g_step = step; }

void rig_window_begin(void) {
    memset(g_phase_cyc, 0, sizeof g_phase_cyc);
    g_t0_us = rig_hw_now_us();
    g_c0 = rig_hw_cycles();
    rig_chan_set(g_cfg.d_window, 1);
}

void rig_phase_begin(rig_phase_t p) {
    rig_chan_set(g_d[p], 1);
    g_phase_c0[p] = rig_hw_cycles();
}

void rig_phase_end(rig_phase_t p) {
    rig_chan_set(g_d[p], 0);
    g_phase_cyc[p] += rig_hw_cycles() - g_phase_c0[p];
}

void rig_window_end_ex(float loss, const char *extra) {
    rig_chan_set(g_cfg.d_window, 0);             /* window low FIRST, then talk */
    uint32_t cyc = rig_hw_cycles() - g_c0;
    uint64_t us = rig_hw_now_us() - g_t0_us;
    int has_extra = extra && *extra;
    emit("win,%lu,%u,%llu,%lu,fwd_cyc=%lu,bwd_cyc=%lu,opt_cyc=%lu,epoch=%lu,step=%lu,loss=%.6g%s%s\r\n",
         (unsigned long)g_window_nr++, (unsigned)g_cfg.steps_per_window,
         (unsigned long long)us, (unsigned long)cyc,
         (unsigned long)g_phase_cyc[RIG_FORWARD], (unsigned long)g_phase_cyc[RIG_BACKWARD],
         (unsigned long)g_phase_cyc[RIG_OPTIM], (unsigned long)g_epoch, (unsigned long)g_step,
         (double)loss, has_extra ? "," : "", has_extra ? extra : "");
}

void rig_window_end(float loss) { rig_window_end_ex(loss, 0); }
