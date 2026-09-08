#include "rig_marker.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "rig_hw.h"

static rig_config_t g_cfg;
static uint8_t  g_pin[3];
static uint32_t g_window_nr;
static uint64_t g_t0_us;
static uint32_t g_c0, g_phase_c0[3], g_phase_cyc[3];
static uint32_t g_epoch, g_step;

/* 256, not 192: the spec line is the longest record -- steps/batch/config plus
 * the caller's extra_spec plus the 56-byte markers= tail. A real config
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

void rig_init(const rig_config_t *cfg) {
    g_cfg = *cfg;
    g_pin[RIG_FORWARD] = cfg->pin_forward;
    g_pin[RIG_BACKWARD] = cfg->pin_backward;
    g_pin[RIG_OPTIM] = cfg->pin_optim;
    g_window_nr = 0;
    g_epoch = g_step = 0;
    rig_hw_init(cfg);
    emit("boot,%s,chip=%s,sys_clk_khz=%lu,dwt_cyccnt=%s%s%s\r\n",
         cfg->name, rig_hw_chip_name(), (unsigned long)rig_hw_sys_clk_khz(),
         rig_hw_dwt_available() ? "yes" : "no",
         cfg->extra_boot ? "," : "", cfg->extra_boot ? cfg->extra_boot : "");
    emit("spec,steps_per_window=%u,batch=%u,config=%s,%s%smarkers=D%u:window|D%u:forward|D%u:backward|D%u:optim\r\n",
         (unsigned)cfg->steps_per_window, (unsigned)cfg->batch, cfg->config_id,
         cfg->extra_spec ? cfg->extra_spec : "", cfg->extra_spec ? "," : "",
         (unsigned)cfg->d_window, (unsigned)cfg->d_forward,
         (unsigned)cfg->d_backward, (unsigned)cfg->d_optim);
}

void rig_set_epoch(uint32_t epoch, uint32_t step) { g_epoch = epoch; g_step = step; }

void rig_window_begin(void) {
    memset(g_phase_cyc, 0, sizeof g_phase_cyc);
    g_t0_us = rig_hw_now_us();
    g_c0 = rig_hw_cycles();
    rig_hw_gpio(g_cfg.pin_window, 1);
}

void rig_phase_begin(rig_phase_t p) {
    rig_hw_gpio(g_pin[p], 1);
    g_phase_c0[p] = rig_hw_cycles();
}

void rig_phase_end(rig_phase_t p) {
    rig_hw_gpio(g_pin[p], 0);
    g_phase_cyc[p] += rig_hw_cycles() - g_phase_c0[p];
}

void rig_window_end_ex(float loss, const char *extra) {
    rig_hw_gpio(g_cfg.pin_window, 0);            /* D0 low FIRST, then talk */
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
