/*
 * rig_selftest -- validiert das Energie-Messrig gegen bekannte Sollwerte.
 *
 * Alle acht Signale des PPK2-Logic-Ports (GP2..GP9 -> D0..D7), jedes mit
 * eigener Pulsbreite, damit ein vertauschter oder toter Draht auffaellt.
 * Die Messung steuert die Firmware selbst ueber UART (!rig,start / !rig,end).
 *
 * Zeitstruktur (spec §9; die Zahlen sind die Referenzwahrheit, gegen die der
 * Host seine Auswertung und die UART-Schnittgenauigkeit prueft):
 *
 *   rig_init | 100 ms | start | 50 ms | 20 Frames a 100 ms | 50 ms | end | idle
 *
 *   Frame: alle acht Signale steigen mit EINEM Registerschreibzugriff, Last
 *   laeuft, Signal n faellt nach (n+1) ms (Signal 7 nach 8 ms, die Last endet
 *   mit ihm), Ruhe bis 100 ms.
 *
 * Bezugspunkt fuer start/end ist der BEGINN der UART-Uebertragung: der Host
 * rechnet die Uebertragungszeit der Zeile heraus. uart_write_blocking kehrt
 * zurueck, sobald die 14 Bytes im 32-Byte-FIFO liegen, die Uebertragung
 * beginnt also beim Aufruf. Alle Zeitpunkte sind absolut (sleep_until auf
 * geplante Zeiten), damit sich keine Verzoegerungen aufsummieren:
 *   erste Flanke  = t_start + 50 ms
 *   Frame k steigt bei t_start + 50 ms + k * 100 ms
 *   end           = Fall von Signal 7 im letzten Frame + 50 ms
 *                 = t_start + 50 ms + 19 * 100 ms + 8 ms + 50 ms
 * Gemessene Spanne also 2008 ms.
 *
 * Kein Teil eines Benchmarks: hier geht es ausschliesslich darum, den
 * Host-Pfad gegen bekannte Sollwerte auszumessen.
 */

#include <stdint.h>

#include "pico/stdlib.h"

#include "rig_marker.h"

/* --- Referenzwahrheit ---------------------------------------------------- */
#define FRAMES        20
#define FRAME_MS     100
#define SYNC_GAP_MS   50   /* start -> erste Flanke, letzte Flanke -> end */
#define PRE_START_MS 100   /* rig_init -> start */
#define N_SIGNALS      8   /* Signal n faellt nach (n+1) ms */

#define STR_(x) #x
#define STR(x) STR_(x)
#define SPEC_EXTRA "frames=" STR(FRAMES) ",frame_ms=" STR(FRAME_MS) \
                   ",sync_gap_ms=" STR(SYNC_GAP_MS)

/* --- Last ---------------------------------------------------------------- */
/* Rechentyp zur Uebersetzungszeit waehlbar: -DRIG_WORK_INT=1 fuer Integer.
 * Damit lassen sich zwei Messpunkte bauen, die sich NUR in der Art der Arbeit
 * unterscheiden -- gleiche Pulsbreiten, anderer Strom. Nur die gewaehlte
 * Variante wird uebersetzt (keine unbenutzte static-Funktion).
 *
 * Die Arbeit prueft ihre Frist nach JEDER Iteration. Ein Block von 50
 * Iterationen dauert auf dem M0+ (Software-Float) rund 100 us; mit
 * blockweiser Pruefung ueberzog der RP2040 am 2026-09-15 um 40..110 us, der
 * RP2350 mit FPU nicht messbar. Eine Iteration kostet auf dem M0+ ~2 us, das
 * ist der maximale Ueberhang je Flanke -- unter 1 % auch des 1-ms-Pulses. */
#ifndef RIG_WORK_INT
#define RIG_WORK_INT 0
#endif
#if RIG_WORK_INT
#define WORK_NAME "int32"
static volatile uint32_t i_sink;

static void work(absolute_time_t end) {        /* Integer -- deutlich guenstiger */
    uint32_t x = i_sink | 1u;
    do { x = x * 1664525u + 1013904223u; } while (!time_reached(end));
    i_sink = x;
}
#else
#define WORK_NAME "float32"
static volatile float f_sink;

static void work(absolute_time_t end) {        /* Float -- auf M0+ Software-Emulation */
    float a = 1.000001f, b = 0.999999f, acc = 1.0f;
    do { acc = acc * a + b; acc = acc * b + a; } while (!time_reached(end));
    f_sink = acc;
}
#endif

/* Ein Frame ab `rise`: gemeinsame Flanke, dann faellt Signal n bei
 * rise + (n+1) ms. Zeitgebunden, nicht iterationsgebunden -- damit die
 * Pulsbreiten auf RP2040 und RP2350 identisch sind, obwohl nur einer eine
 * FPU hat. */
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
    cfg.signals = 0xFF;                       /* alle acht */
    rig_init(&cfg);

    absolute_time_t t_start = delayed_by_ms(get_absolute_time(), PRE_START_MS);
    sleep_until(t_start);
    rig_measure_start();

    absolute_time_t rise = delayed_by_ms(t_start, SYNC_GAP_MS);
    for (int k = 0; k < FRAMES; k++) {
        frame(rise);
        if (k < FRAMES - 1) rise = delayed_by_ms(rise, FRAME_MS);
    }
    /* rise ist jetzt der Anstieg des letzten Frames, Signal 7 fiel 8 ms danach. */
    sleep_until(delayed_by_ms(rise, N_SIGNALS + SYNC_GAP_MS));
    rig_measure_end();

    while (true) {
        sleep_ms(1000);                       /* Ruhe, gleichmaessiger Strom */
    }
}
