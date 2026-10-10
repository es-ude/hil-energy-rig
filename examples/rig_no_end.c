/*
 * rig_no_end -- startet die Messung und beendet sie nie.
 *
 * Fuer die Pfade, die der Selbsttest nicht erreicht, weil er nach rund 2 s
 * `!rig,end` sendet:
 *
 *   * Abbruch:      `rigctl cancel <job-id>` waehrend der Messung
 *   * lange Spanne: Ende nur ueber `max_duration_s` (sample-genau)
 *
 * Zeitstruktur:
 *
 *   rig_init | 100 ms | start | 50 ms | Puls alle 100 ms, endlos
 *
 *   Puls: signal 0 steigt, Last laeuft PULSE_MS lang, signal 0 faellt.
 *   Alle Zeitpunkte absolut (sleep_until), damit sich nichts aufsummiert:
 *   Puls k steigt bei t_start + 50 ms + k * 100 ms.
 *
 * Damit liefert jede Spanne in channels.csv eine bekannte Pulsdauer
 * (10 ms), eine bekannte Pulszahl (rund 10 je Sekunde Spanne) und einen
 * gleichmaessigen Strom -- eine lange Spanne zeigt so auch Drift oder
 * verlorene Samples. `rig_measure_end()` wird nie gerufen.
 */

#include <stdint.h>

#include "pico/stdlib.h"

#include "rig_marker.h"

#define PRE_START_MS 100   /* rig_init -> start */
#define SYNC_GAP_MS   50   /* start -> erste Flanke */
#define PERIOD_MS    100
#define PULSE_MS      10

#define STR_(x) #x
#define STR(x) STR_(x)
#define SPEC_EXTRA "period_ms=" STR(PERIOD_MS) ",pulse_ms=" STR(PULSE_MS) ",end=never"

static volatile float f_sink;

/* Rechenlast bis `end`, Frist nach jeder Iteration geprueft (wie rig_selftest). */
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
    cfg.signals = 0x01;                       /* nur signal 0 */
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
