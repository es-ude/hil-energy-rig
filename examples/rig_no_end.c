/*
 * rig_no_end -- starts the measurement and never ends it.
 *
 * For the paths the selftest cannot reach, because it sends `!rig,end`
 * after about 2 s:
 *
 *   * cancel:     `rigctl cancel <job-id>` while measuring
 *   * long span:  end only through `max_duration_s` (sample-exact)
 *
 * Time structure:
 *
 *   rig_init | 100 ms | start | 50 ms | a pulse every 100 ms, forever
 *
 *   Pulse: signal 0 rises, load runs for PULSE_MS, signal 0 falls.
 *   All points absolute (sleep_until), so nothing accumulates:
 *   pulse k rises at t_start + 50 ms + k * 100 ms.
 *
 * Every span thus yields a known pulse duration (10 ms), a known pulse count
 * (about 10 per second of span) and a steady current in channels.csv -- a
 * long span also shows drift or lost samples. `rig_measure_end()` is never
 * called.
 */

#include <stdint.h>

#include "pico/stdlib.h"

#include "rig_marker.h"

#define PRE_START_MS 100   /* rig_init -> start */
#define SYNC_GAP_MS   50   /* start -> first edge */
#define PERIOD_MS    100
#define PULSE_MS      10

#define STR_(x) #x
#define STR(x) STR_(x)
#define SPEC_EXTRA "period_ms=" STR(PERIOD_MS) ",pulse_ms=" STR(PULSE_MS) ",end=never"

static volatile float f_sink;

/* Compute load until `end`, deadline checked after every iteration (as in rig_selftest). */
static void work(absolute_time_t end) {
    float a = 1.000001f, b = 0.999999f, acc = 1.0f;
    do { acc = acc * a + b; acc = acc * b + a; } while (!time_reached(end));
    f_sink = acc;
}

int main(void) {
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "rig_no_end";
    cfg.config_id = "rig_no_end";
    cfg.extra_spec = SPEC_EXTRA;
    cfg.signals = 0x01;                       /* signal 0 only */
    rig_init(&cfg);

    absolute_time_t t_start = delayed_by_ms(get_absolute_time(), PRE_START_MS);
    sleep_until(t_start);
    rig_measure_start();

    absolute_time_t rise = delayed_by_ms(t_start, SYNC_GAP_MS);
    while (true) {
        sleep_until(rise);
        rig_signal_set(0, 1);
        work(delayed_by_ms(rise, PULSE_MS));
        rig_signal_set(0, 0);
        rise = delayed_by_ms(rise, PERIOD_MS);
    }
}
