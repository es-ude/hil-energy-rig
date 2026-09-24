/*
 * rig_selftest -- validiert das Energie-Messrig gegen bekannte Referenzwerte.
 *
 * Alle acht Kanaele des PPK2-Logic-Ports, jeder mit eigener Signatur, damit
 * ein vertauschter oder toter Draht auffaellt:
 *
 *   GP2 -> D0   Messfenster: umschliesst N identische "Trainingsschritte"
 *   GP3 -> D1   Phase Forward    (10x 2000 us je Fenster)
 *   GP4 -> D2   Phase Backward   (10x 2500 us)
 *   GP5 -> D3   Phase Optimizer  (10x  500 us)
 *   GP6..GP9 -> D4..D7   s4..s7: in der Pause 5 ms nach dem Fenster steigen
 *               alle vier mit EINEM Registerschreibzugriff, fallen nach
 *               1/2/3/4 ms. Ausserhalb des Fensters: E_step bleibt gleich.
 *
 * Zeitstruktur (die Zahlen sind die Referenzwahrheit, gegen die der Host
 * seine Auswertung prueft):
 *
 *   |<---------------- Fenster 50 ms, GP2 high ---------------->|<- 50 ms ->|
 *   [ Step 0 ][ Step 1 ] ...  [ Step 9 ]                         idle + s4..s7
 *     Step = Forward 2000 us + Backward 2500 us + Optimizer 500 us = 5 ms
 *
 * Ergibt 10 Hz Fensterrate und 10 Steps je Fenster.
 *
 * Dies ist NICHT die Benchmark-Firmware aus es-ude/OnDeviceTraining#419.
 * Sie spricht ueber rig_marker zwar dasselbe Protokoll, trainiert aber nichts;
 * hier geht es ausschliesslich darum, den Host-Pfad gegen bekannte Sollwerte
 * auszumessen.
 */

#include <math.h>

#include "pico/stdlib.h"

#include "rig_marker.h"

/* --- Referenzwahrheit ---------------------------------------------------- */
#define STEPS_PER_WINDOW  10
#define FORWARD_US      2000
#define BACKWARD_US     2500
#define OPTIM_US         500
#define IDLE_MS           50   /* Pause zwischen den Fenstern */

/* Die Phasendauern gehen als Text in die spec-Zeile. Ueber den Praeprozessor
 * gebaut, damit die Zahlen genau einmal dastehen -- der Host prueft seine
 * Auswertung gegen diese Sollwerte (README "Phasen-Split"). */
#define STR_(x) #x
#define STR(x) STR_(x)
#define SPEC_EXTRA "forward_us=" STR(FORWARD_US) \
                   ",backward_us=" STR(BACKWARD_US) \
                   ",optim_us=" STR(OPTIM_US) \
                   ",idle_ms=" STR(IDLE_MS)

/* --- Last ---------------------------------------------------------------- */
static volatile float f_sink;
static volatile uint32_t i_sink;

/* Die Arbeit prueft ihre Frist nach JEDER Iteration. Ein Block von 50
 * Iterationen dauert auf dem M0+ (Software-Float) rund 100 us; mit
 * blockweiser Pruefung ueberzog der RP2040 die Phasen am 2026-09-15 um
 * 40..110 us (2060/2540/610 statt 2000/2500/500 us), der RP2350 mit FPU
 * nicht messbar. Eine Iteration kostet auf dem M0+ ~2 us, das ist der
 * maximale Ueberhang je Phase -- unter 1 % auch der 500-us-Phase. */
static void work_fp(absolute_time_t end) {     /* Float -- auf M0+ Software-Emulation */
    float a = 1.000001f, b = 0.999999f, acc = 1.0f;
    do { acc = acc * a + b; acc = acc * b + a; } while (!time_reached(end));
    f_sink = acc;
}

static void work_int(absolute_time_t end) {    /* Integer -- deutlich guenstiger */
    uint32_t x = i_sink | 1u;
    do { x = x * 1664525u + 1013904223u; } while (!time_reached(end));
    i_sink = x;
}

/* Rechentyp zur Uebersetzungszeit waehlbar: -DRIG_WORK_INT=1 fuer Integer.
 * Damit lassen sich zwei Messpunkte bauen, die sich NUR in der Art der Arbeit
 * unterscheiden -- gleiche Phasendauern, anderer Strom. Das ist die Struktur,
 * die der spaetere Vergleich FLOAT32 gegen SYM_INT32 haben wird. */
#ifndef RIG_WORK_INT
#define RIG_WORK_INT 0
#endif
#if RIG_WORK_INT
#define WORK_FN   work_int
#define WORK_NAME "int32"
#else
#define WORK_FN   work_fp
#define WORK_NAME "float32"
#endif

/* Signatur auf D4..D7 (spec 2026-09-24 §6.1), in der Pause nach dem Fenster. */
#define SIG_DELAY_MS 5
#define SIG_CHANNELS 0xF0u        /* D4..D7 */

static void signature(void) {
    sleep_ms(SIG_DELAY_MS);
    rig_chan_put(SIG_CHANNELS, SIG_CHANNELS);    /* gemeinsame Flanke */
    for (uint8_t ch = 4; ch <= 7; ch++) {        /* D4 1 ms ... D7 4 ms */
        sleep_ms(1);
        rig_chan_set(ch, 0);
    }
}

/* Marker setzen, bis zum Ablauf der Zeit arbeiten, Marker loeschen.
 * Zeitgebunden, nicht iterationsgebunden -- damit die Phasendauern auf
 * RP2040 und RP2350 identisch sind, obwohl nur einer eine FPU hat. */
static void phase(rig_phase_t p, uint32_t us, void (*work)(absolute_time_t)) {
    absolute_time_t end = delayed_by_us(get_absolute_time(), us);
    rig_phase_begin(p);
    work(end);
    rig_phase_end(p);
}

int main(void) {
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "rig_selftest";
    cfg.config_id = "rig_selftest";
    cfg.extra_boot = "work=" WORK_NAME;
    cfg.extra_spec = SPEC_EXTRA;
    cfg.steps_per_window = STEPS_PER_WINDOW;
    cfg.batch = 1;              /* ein Optimizer-Schritt je Forward/Backward */
    cfg.chan_names[4] = "s4"; cfg.chan_names[5] = "s5";
    cfg.chan_names[6] = "s6"; cfg.chan_names[7] = "s7";
    rig_init(&cfg);

    uint32_t window = 0;

    while (true) {
        rig_set_epoch(0, window++);
        rig_window_begin();
        for (int s = 0; s < STEPS_PER_WINDOW; s++) {
            phase(RIG_FORWARD,  FORWARD_US,  WORK_FN);
            phase(RIG_BACKWARD, BACKWARD_US, WORK_FN);
            phase(RIG_OPTIM,    OPTIM_US,    WORK_FN);
        }
        rig_window_end(NAN);    /* der Selbsttest hat keinen Loss */
        signature();            /* SIG_DELAY_MS + 4 ms der Pause */
        sleep_ms(IDLE_MS - SIG_DELAY_MS - 4);
    }
}
