#include "rig_marker.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "rig_hw.h"

static uint8_t g_mask;             /* driven signals; 0 after an invalid config */
static int     g_started, g_ended; /* control words already sent */

/* Every record goes out as "\r\n<body>\r\n" in ONE UART write; EMIT_MAX is
 * the longest record with both CRLFs. The spec line is the longest one:
 * config plus the signals= list (at most 15 bytes) plus the caller's
 * extra_spec. */
#define EMIT_MAX 255
#define BODY_MAX (EMIT_MAX - 4)
#define SPEC_FIXED "spec,config=%s,signals=%s"

static char g_buf[EMIT_MAX + 1];   /* "\r\n" + body (+ NUL of the format) + "\r\n" */

/* Frames the body at g_buf + 2 (len bytes, len <= BODY_MAX) with CRLF on
 * both sides and sends it in one write. */
static void send_record(size_t len) {
    g_buf[0] = '\r'; g_buf[1] = '\n';
    g_buf[2 + len] = '\r'; g_buf[3 + len] = '\n';
    rig_hw_uart_write(g_buf, len + 4);
}

/* All records but spec. vsnprintf reports the length that WOULD have been
 * needed; clamp before the write or the UART streams memory garbage into the
 * measurement log. A cut record still gets its closing "\r\n": it must stay a
 * SHORT line the host parser rejects, never one that swallows the next
 * record. The cut goes back to the last ',' so the line ends after a COMPLETE
 * field: "acc=61/64" cut to "acc=6" would read as a number, not as damage. */
static void emit(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void emit(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(g_buf + 2, BODY_MAX + 1, fmt, ap);
    va_end(ap);
    if (n < 0) return;
    size_t len = (size_t)n;
    if (len > BODY_MAX) {
        len = BODY_MAX;
        while (len > 0 && g_buf[2 + len - 1] != ',') len--;
        if (len > 0) len--;                      /* drop the ',' too */
    }
    send_record(len);
}

/* The spec line. The generic cut of emit() would fall back to the last ','
 * inside the record buffer, and with a long config_id that ',' lies BEFORE
 * signals= -- the host would then see a spec line without its signal list.
 * So the fixed part (config + signals=, rig_init checked that it fits) is
 * never cut; extra_spec follows only in COMPLETE fields that fit behind it,
 * and is dropped entirely when not even its first field fits. */
static void emit_spec(const char *config_id, const char *list, const char *extra) {
    char *body = g_buf + 2;
    int n = snprintf(body, BODY_MAX + 1, SPEC_FIXED, config_id, list);
    if (n < 0 || n > BODY_MAX) return;          /* rig_init emitted err instead */
    size_t len = (size_t)n;
    if (extra && *extra) {
        size_t room = BODY_MAX - len;           /* for ',' + whole fields of extra */
        size_t keep = 0, i = 0;
        for (;;) {
            while (extra[i] && extra[i] != ',') i++;   /* i: end of this field */
            if (1 + i > room) break;
            keep = i;
            if (!extra[i]) break;
            i++;
        }
        if (keep) {
            body[len++] = ',';
            memcpy(body + len, extra, keep);
            len += keep;
        }
    }
    send_record(len);
}

const char *rig_chip_name(void) { return rig_hw_chip_name(); }

/* "0|1|4" for the driven signals, "none" for a pure power capture. */
static const char *signal_list(uint8_t mask, char out[16]) {
    size_t len = 0;
    for (int n = 0; n < 8; n++) {
        if (!(mask & (1u << n))) continue;
        if (len) out[len++] = '|';
        out[len++] = (char)('0' + n);
    }
    out[len] = '\0';
    return len ? out : "none";
}

void rig_init(const rig_config_t *cfg) {
    char buf[16];
    const char *list = signal_list(cfg->signals, buf);
    const char *bad = 0;
    /* GP0/GP1 are the UART; signal 7 must not lie past GP29. */
    if (cfg->pin_d0 < 2 || cfg->pin_d0 > 22)
        bad = "pin_d0";
    /* The fixed part of the spec line must fit one record whole: emit_spec
     * never cuts it (a long config_id). extra_spec may be shortened or
     * dropped, it comes last. */
    else if (snprintf(NULL, 0, SPEC_FIXED, cfg->config_id, list) > BODY_MAX)
        bad = "long";
    g_started = g_ended = 0;
    g_mask = bad ? 0 : cfg->signals;   /* invalid: the pins stay untouched (pin_d0 may be wrong) */
    rig_hw_init(cfg);
    if (g_mask)
        rig_hw_signal_init(cfg->pin_d0, g_mask);
    int has_boot = cfg->extra_boot && *cfg->extra_boot;
    emit("boot,%s,chip=%s,sys_clk_khz=%lu,dwt_cyccnt=%s%s%s",
         cfg->name, rig_hw_chip_name(), (unsigned long)rig_hw_sys_clk_khz(),
         rig_hw_dwt_available() ? "yes" : "no",
         has_boot ? "," : "", has_boot ? cfg->extra_boot : "");
    if (bad) {                         /* no spec line: the host refuses the job */
        emit("err,signals,%s", bad);
        return;
    }
    emit_spec(cfg->config_id, list, cfg->extra_spec);
}

void rig_signal_put(uint8_t mask, uint8_t value) {
    mask &= g_mask;
    if (mask) rig_hw_signal_put(mask, (uint8_t)(value & mask));
}

void rig_signal_set(uint8_t n, int level) {
    if (n > 7) return;
    uint8_t bit = (uint8_t)(1u << n);
    rig_signal_put(bit, level ? bit : 0);
}

/* Not tied to a valid config: after an err line the start still goes out,
 * so the host fails at once ("start before a valid spec line") instead of
 * waiting for timeout_s. */
void rig_measure_start(void) {
    if (g_started) return;
    g_started = 1;
    emit("!rig,start");
}

void rig_measure_end(void) {
    if (!g_started || g_ended) return;
    g_ended = 1;
    emit("!rig,end");
}
