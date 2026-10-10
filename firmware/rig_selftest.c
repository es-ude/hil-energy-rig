/*
 * rig_selftest -- validates the energy measurement rig against known reference values.
 *
 * All eight signals of the PPK2 logic port (GP2..GP9 -> D0..D7), each with
 * its own pulse width, so that a swapped or dead wire stands out.
 * The firmware controls the measurement itself over UART (!rig,start / !rig,end).
 *
 * Timing structure (spec §9; the numbers are the reference truth against which the
 * host checks its evaluation and the UART cut accuracy):
 *
 *   rig_init | 100 ms | start | 50 ms | 20 frames of 100 ms | 50 ms | end | idle
 *
 *   Frame: all eight signals rise with ONE register write, the load
 *   runs, signal n falls after (n+1) ms (signal 7 after 8 ms, the load ends
 *   with it), idle until 100 ms.
 *
 * The reference point for start/end is the BEGINNING of the UART transmission: the host
 * subtracts the transmission time of the line. uart_write_blocking returns
 * as soon as the 14 bytes are in the 32-byte FIFO, so the transmission
 * begins at the call. All points in time are absolute (sleep_until on
 * scheduled times), so that no delays accumulate:
 *   first edge    = t_start + 50 ms
 *   frame k rises at t_start + 50 ms + k * 100 ms
 *   end           = fall of signal 7 in the last frame + 50 ms
 *                 = t_start + 50 ms + 19 * 100 ms + 8 ms + 50 ms
 * Measured span is therefore 2008 ms.
 *
 * Not part of a benchmark: the sole purpose here is to measure the
 * host path against known reference values.
 */

#include <stdint.h>

#include "pico/stdlib.h"

#include "rig_marker.h"

/* --- Reference truth ----------------------------------------------------- */
#define FRAMES        20
#define FRAME_MS     100
#define SYNC_GAP_MS   50   /* start -> first edge, last edge -> end */
#define PRE_START_MS 100   /* rig_init -> start */
#define N_SIGNALS      8   /* signal n falls after (n+1) ms */

#define STR_(x) #x
#define STR(x) STR_(x)
#define SPEC_EXTRA "frames=" STR(FRAMES) ",frame_ms=" STR(FRAME_MS) \
                   ",sync_gap_ms=" STR(SYNC_GAP_MS)

/* --- Load ---------------------------------------------------------------- */
/* Arithmetic type selectable at compile time: -DRIG_WORK_INT=1 for integer.
 * This allows building two measurement points that differ ONLY in the kind of
 * work -- same pulse widths, different current. Only the selected
 * variant is compiled (no unused static function).
 *
 * The work checks its deadline after EVERY iteration. A block of 50
 * iterations takes about 100 us on the M0+ (software float); with
 * block-wise checking the RP2040 overran by 40..110 us on 2026-09-15, the
 * RP2350 with FPU not measurably. One iteration costs ~2 us on the M0+, which
 * is the maximum overhang per edge -- below 1 % even of the 1 ms pulse. */
#ifndef RIG_WORK_INT
#define RIG_WORK_INT 0
#endif
#if RIG_WORK_INT
#define WORK_NAME "int32"
static volatile uint32_t i_sink;

static void work(absolute_time_t end) {        /* integer -- considerably cheaper */
    uint32_t x = i_sink | 1u;
    do { x = x * 1664525u + 1013904223u; } while (!time_reached(end));
    i_sink = x;
}
#else
#define WORK_NAME "float32"
static volatile float f_sink;

static void work(absolute_time_t end) {        /* float -- software emulation on M0+ */
    float a = 1.000001f, b = 0.999999f, acc = 1.0f;
    do { acc = acc * a + b; acc = acc * b + a; } while (!time_reached(end));
    f_sink = acc;
}
#endif

/* One frame from `rise`: common edge, then signal n falls at
 * rise + (n+1) ms. Time-bound, not iteration-bound -- so that the
 * pulse widths are identical on RP2040 and RP2350, although only one has an
 * FPU. */
static void frame(absolute_time_t rise) {
    sleep_until(rise);
    rig_signal_put(0xFF, 0xFF);
    for (uint8_t n = 0; n < N_SIGNALS; n++) {
        work(delayed_by_ms(rise, n + 1u));
        rig_signal_set(n, 0);
    }
}

int main(void) {
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "rig_selftest";
    cfg.config_id = "rig_selftest";
    cfg.extra_boot = "work=" WORK_NAME;
    cfg.extra_spec = SPEC_EXTRA;
    cfg.signals = 0xFF;                       /* all eight */
    rig_init(&cfg);

    absolute_time_t t_start = delayed_by_ms(get_absolute_time(), PRE_START_MS);
    sleep_until(t_start);
    rig_measure_start();

    absolute_time_t rise = delayed_by_ms(t_start, SYNC_GAP_MS);
    for (int k = 0; k < FRAMES; k++) {
        frame(rise);
        if (k < FRAMES - 1) rise = delayed_by_ms(rise, FRAME_MS);
    }
    /* rise is now the rise of the last frame, signal 7 fell 8 ms after it. */
    sleep_until(delayed_by_ms(rise, N_SIGNALS + SYNC_GAP_MS));
    rig_measure_end();

    while (true) {
        sleep_ms(1000);                       /* idle, steady current */
    }
}
