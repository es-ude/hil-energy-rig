/*
 * rig_no_start -- boots, announces itself and never starts the measurement.
 *
 * For the path "no measurement start within timeout_s": the firmware sends
 * only `boot` and `spec` (rig_init), never `!rig,start`. rig-run has to fail
 * the job after `timeout_s`, power the DUT off and release the rig. The
 * selftest cannot reach this reliably: its `!rig,start` arrives about 0.1 s
 * after flashing, and `timeout_s` is an integer that also covers settling and
 * flashing.
 *
 * Afterwards signal 0 blinks once per second (10 ms high) -- a sign of life on
 * the logic port for anyone checking with smoke_ppk2.py --logic. With
 * `start = "boot"` the measurement still starts at power-on; without
 * `rig_measure_start()` the firmware sends no `!rig,end`, so the span ends
 * after `max_duration_s` (INTERFACE.md §5).
 */

#include <stdint.h>

#include "pico/stdlib.h"

#include "rig_marker.h"

#define PERIOD_MS 1000
#define PULSE_MS    10

#define STR_(x) #x
#define STR(x) STR_(x)
#define SPEC_EXTRA "period_ms=" STR(PERIOD_MS) ",pulse_ms=" STR(PULSE_MS) ",start=never"

int main(void) {
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "rig_no_start";
    cfg.config_id = "rig_no_start";
    cfg.extra_spec = SPEC_EXTRA;
    cfg.signals = 0x01;                       /* signal 0 only */
    rig_init(&cfg);

    absolute_time_t rise = delayed_by_ms(get_absolute_time(), PERIOD_MS);
    while (true) {
        sleep_until(rise);
        rig_signal_set(0, 1);
        sleep_ms(PULSE_MS);
        rig_signal_set(0, 0);
        rise = delayed_by_ms(rise, PERIOD_MS);
    }
}
