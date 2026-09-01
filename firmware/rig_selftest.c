/*
 * rig_selftest -- validiert alle vier Kanaele des Energie-Messrigs auf einmal:
 *
 *   1. Flash-Pfad   : laeuft ueberhaupt nach openocd-program/reset an
 *   2. Stromtrace   : Last-/Idle-Wechsel muss im PPK2-Stromverlauf sichtbar sein
 *   3. Logic-Port   : GP2 toggelt ~10 Hz -> PPK2 D0
 *   4. UART         : eine Zeile "tick,<n>" pro Sekunde auf GP0/GP1 -> Probe
 *
 * Der Clou fuer die Rig-Validierung: die Last liegt *innerhalb* der GP2-High-
 * Phase.  Damit muss der Stromtrace eine Stufe zeigen, die zeitlich exakt auf
 * die D0-Flanken faellt.  Genau diese Marker-zu-Strom-Ausrichtung braucht das
 * spaetere Messskript -- ein blanker Blinky wuerde sie nicht pruefen.
 *
 * Dies ist NICHT die Benchmark-Firmware aus es-ude/OnDeviceTraining#419.
 */

#include <stdio.h>

#include "pico/stdlib.h"
#include "hardware/clocks.h"
#include "hardware/gpio.h"
#include "hardware/uart.h"

#define MARKER_PIN   2         /* GP2 -> PPK2 Logic D0 */
#define UART_ID      uart0
#define UART_TX_PIN  0         /* GP0 */
#define UART_RX_PIN  1         /* GP1 */
#define UART_BAUD    115200

/* Fester Systemtakt. RP2040 laeuft nominal auf 125 MHz, RP2350 auf 150 MHz --
 * beides der jeweilige Standardtakt, kein Uebertakten. */
#if PICO_RP2350
#define RIG_SYS_CLK_KHZ 150000
#else
#define RIG_SYS_CLK_KHZ 125000
#endif

#define HALF_PERIOD_MS 50      /* 50 ms high + 50 ms low = 10 Hz auf GP2 */

/* Busy-Work waehrend der High-Phase; volatile verhindert Wegoptimieren. */
static volatile float sink;

static void burn_fp(uint32_t iters) {
    float a = 1.000001f, b = 0.999999f, acc = 1.0f;
    for (uint32_t i = 0; i < iters; i++) {
        acc = acc * a + b;
        acc = acc * b + a;
    }
    sink = acc;
}

/* Last fuer eine feste Zeitspanne, NICHT fuer eine feste Iterationszahl.
 *
 * Der RP2040 (Cortex-M0+) hat keine FPU und rechnet Float in Software, der
 * RP2350 (Cortex-M33) hat eine. Bei fester Iterationszahl waere die
 * High-Phase auf den beiden Boards um etwa eine Groessenordnung
 * verschieden und der 10-Hz-Marker damit auf einem von beiden kaputt.
 * Zeitgebunden liefert beides sauber 50 ms High -- was dieser Selbsttest
 * braucht, denn er prueft die Marker-zu-Strom-Ausrichtung, nicht den
 * Rechendurchsatz. */
static void burn_for_ms(uint32_t ms) {
    absolute_time_t end = make_timeout_time_ms(ms);
    do {
        burn_fp(200);
    } while (!time_reached(end));
}

int main(void) {
    set_sys_clock_khz(RIG_SYS_CLK_KHZ, true);

    uart_init(UART_ID, UART_BAUD);
    gpio_set_function(UART_TX_PIN, GPIO_FUNC_UART);
    gpio_set_function(UART_RX_PIN, GPIO_FUNC_UART);
    uart_set_format(UART_ID, 8, 1, UART_PARITY_NONE);
    uart_set_hw_flow(UART_ID, false, false);

    gpio_init(MARKER_PIN);
    gpio_set_dir(MARKER_PIN, GPIO_OUT);
    gpio_put(MARKER_PIN, 0);

#ifdef PICO_DEFAULT_LED_PIN
    gpio_init(PICO_DEFAULT_LED_PIN);
    gpio_set_dir(PICO_DEFAULT_LED_PIN, GPIO_OUT);
#endif

    char banner[96];
    int n = snprintf(banner, sizeof banner,
                     "boot,rig_selftest,chip=%s,sys_clk_khz=%u\r\n",
#if PICO_RP2350
                     "rp2350",
#else
                     "rp2040",
#endif
                     (unsigned)(clock_get_hz(clk_sys) / 1000u));
    uart_write_blocking(UART_ID, (const uint8_t *)banner, (size_t)n);

    uint32_t tick = 0;      /* Sekundenzaehler fuer die UART-Zeile */
    uint32_t halves = 0;    /* gezaehlte 50-ms-Halbperioden          */

    while (true) {
        /* --- High-Phase: Marker an, Last an ------------------------------ */
        gpio_put(MARKER_PIN, 1);
        burn_for_ms(HALF_PERIOD_MS);
        gpio_put(MARKER_PIN, 0);

        /* --- Low-Phase: Marker aus, moeglichst wenig Strom --------------- */
        sleep_ms(HALF_PERIOD_MS);

        halves++;
#ifdef PICO_DEFAULT_LED_PIN
        /* LED bei 1 Hz: 10 Halbperioden = 1 s.
         *
         * ACHTUNG, am 2026-09-01 auf dem Pico 1 ausgemessen: die Onboard-LED
         * zieht 2,63 mA und schlaegt damit voll auf die Energie je
         * Marker-Fenster durch -- 4,52 mJ mit LED gegen 4,09 mJ ohne, also
         * 10,5 %. Im Trace erscheint das als sauber bimodale Verteilung in
         * Bloecken von 10 Fenstern, nicht als Streuung.
         *
         * Fuer diesen Selbsttest ist die LED erwuenscht (Sichtkontrolle) und
         * der Effekt ein gutes Beispiel dafuer, dass das Rig so etwas
         * ueberhaupt aufloest. Fuer die Benchmark-Firmware aus #419 gilt das
         * Gegenteil: jeder Verbraucher, der unabhaengig von den
         * Trainingsphasen schaltet, verfaelscht die mJ/Step. LED und andere
         * Peripherie dort waehrend der Messfenster konstant halten. */
        gpio_put(PICO_DEFAULT_LED_PIN, (halves / 10u) & 1u);
#endif
        if (halves % 10u == 0u) {
            char line[32];
            int m = snprintf(line, sizeof line, "tick,%lu\r\n",
                             (unsigned long)tick++);
            uart_write_blocking(UART_ID, (const uint8_t *)line, (size_t)m);
        }
    }
}
