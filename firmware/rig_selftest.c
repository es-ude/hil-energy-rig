/*
 * rig_selftest -- validiert das Energie-Messrig gegen bekannte Referenzwerte.
 *
 * Vier Kanaele auf den PPK2-Logic-Port:
 *
 *   GP2 -> D0   Messfenster: umschliesst N identische "Trainingsschritte"
 *   GP3 -> D1   Phase Forward
 *   GP4 -> D2   Phase Backward
 *   GP5 -> D3   Phase Optimizer
 *
 * Zeitstruktur (die Zahlen sind die Referenzwahrheit, gegen die der Host
 * seine Auswertung prueft):
 *
 *   |<---------------- Fenster 50 ms, GP2 high ---------------->|<- 50 ms ->|
 *   [ Step 0 ][ Step 1 ] ...  [ Step 9 ]                           idle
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

static void work_fp(void) {          /* Float -- auf M0+ Software-Emulation */
    float a = 1.000001f, b = 0.999999f, acc = 1.0f;
    for (int i = 0; i < 50; i++) { acc = acc * a + b; acc = acc * b + a; }
    f_sink = acc;
}

static void work_int(void) {         /* Integer -- deutlich guenstiger */
    uint32_t x = i_sink | 1u;
    for (int i = 0; i < 50; i++) { x = x * 1664525u + 1013904223u; }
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

/* Marker setzen, bis zum Ablauf der Zeit arbeiten, Marker loeschen.
 * Zeitgebunden, nicht iterationsgebunden -- damit die Phasendauern auf
 * RP2040 und RP2350 identisch sind, obwohl nur einer eine FPU hat. */
static void phase(rig_phase_t p, uint32_t us, void (*work)(void)) {
    absolute_time_t end = delayed_by_us(get_absolute_time(), us);
    rig_phase_begin(p);
    do { work(); } while (!time_reached(end));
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
        sleep_ms(IDLE_MS);
    }
}
