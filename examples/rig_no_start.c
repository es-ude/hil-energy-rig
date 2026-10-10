/*
 * rig_no_start -- bootet, meldet sich und startet die Messung nie.
 *
 * Fuer den Pfad "kein Messbeginn binnen timeout_s": die Firmware sendet nur
 * `boot` und `spec` (rig_init), nie `!rig,start`. rig-run muss den Job nach
 * `timeout_s` scheitern lassen, das DUT stromlos schalten und das Rig
 * freigeben. Mit dem Selbsttest ist das nicht verlaesslich erreichbar: dessen
 * `!rig,start` kommt rund 0,1 s nach dem Flashen, `timeout_s` ist eine ganze
 * Zahl und deckt Settle und Flashen mit ab.
 *
 * Danach blinkt signal 0 im Sekundentakt (10 ms high) -- ein Lebenszeichen auf
 * dem Logic-Port, falls jemand mit smoke_ppk2.py --logic nachsieht. Mit
 * `start = "boot"` beginnt die Messung trotzdem beim Einschalten; ohne
 * `rig_measure_start()` sendet die Firmware aber kein `!rig,end`, die Spanne
 * endet also nach `max_duration_s` (INTERFACE.md §5).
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
    cfg.signals = 0x01;                       /* nur signal 0 */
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
