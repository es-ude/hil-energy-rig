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

#define RIG_SYS_CLK_KHZ  150000    /* fester Systemtakt, wie im Benchmark spaeter */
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
                     "boot,rig_selftest,sys_clk_khz=%u\r\n",
                     (unsigned)(clock_get_hz(clk_sys) / 1000u));
    uart_write_blocking(UART_ID, (const uint8_t *)banner, (size_t)n);

    uint32_t tick = 0;      /* Sekundenzaehler fuer die UART-Zeile */
    uint32_t halves = 0;    /* gezaehlte 50-ms-Halbperioden          */

    while (true) {
        /* --- High-Phase: Marker an, Last an ------------------------------ */
        gpio_put(MARKER_PIN, 1);
        burn_fp(120000u);                 /* fuellt die 50 ms grob aus */
        gpio_put(MARKER_PIN, 0);

        /* --- Low-Phase: Marker aus, moeglichst wenig Strom --------------- */
        sleep_ms(HALF_PERIOD_MS);

        halves++;
#ifdef PICO_DEFAULT_LED_PIN
        /* LED bei 1 Hz: 10 Halbperioden = 1 s */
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
