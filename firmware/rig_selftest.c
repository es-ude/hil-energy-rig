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
 * Sie liefert dieser Firmware gegenueber ein anderes Protokoll; hier geht es
 * ausschliesslich darum, den Host-Pfad gegen bekannte Sollwerte auszumessen.
 */

#include <stdarg.h>
#include <stdio.h>

#include "pico/stdlib.h"
#include "hardware/clocks.h"
#include "hardware/gpio.h"
#include "hardware/uart.h"

/* --- Marker ------------------------------------------------------------- */
#define PIN_WINDOW   2         /* GP2 -> D0 */
#define PIN_FORWARD  3         /* GP3 -> D1 */
#define PIN_BACKWARD 4         /* GP4 -> D2 */
#define PIN_OPTIM    5         /* GP5 -> D3 */

/* --- Referenzwahrheit ---------------------------------------------------- */
#define STEPS_PER_WINDOW  10
#define FORWARD_US      2000
#define BACKWARD_US     2500
#define OPTIM_US         500
#define IDLE_MS           50   /* Pause zwischen den Fenstern */

/* --- UART --------------------------------------------------------------- */
#define UART_ID      uart0
#define UART_TX_PIN  0
#define UART_RX_PIN  1
#define UART_BAUD    115200

#if PICO_RP2350
#define RIG_SYS_CLK_KHZ 150000
#else
#define RIG_SYS_CLK_KHZ 125000
#endif

/* --- DWT-Zyklenzaehler --------------------------------------------------- */
/* Absolute Adressen statt CMSIS-Struktur: die DWT-Definitionen unterscheiden
 * sich zwischen ARMv6-M und ARMv8-M, die Adressen nicht. */
#define DEMCR       (*(volatile uint32_t *)0xE000EDFCu)
#define DWT_CTRL    (*(volatile uint32_t *)0xE0001000u)
#define DWT_CYCCNT  (*(volatile uint32_t *)0xE0001004u)
#define DEMCR_TRCENA      (1u << 24)
#define DWT_CTRL_NOCYCCNT (1u << 25)   /* 1 = kein Zyklenzaehler vorhanden */
#define DWT_CTRL_CYCCNTENA (1u << 0)

static bool dwt_available;

/* Formatiert und sendet eine UART-Zeile.
 *
 * Wichtig: snprintf liefert die Laenge zurueck, die noetig GEWESEN waere,
 * nicht die tatsaechlich geschriebene. Wird dieser Wert ungeprueft an
 * uart_write_blocking gegeben, liest die Uebertragung ueber den Puffer hinaus
 * und schiebt Speichermuell in den Messlog. Deshalb wird hier geklemmt. */
static void uart_emit(const char *fmt, ...) {
    char buf[192];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    if (n < 0) {
        return;
    }
    if (n > (int)sizeof buf - 1) {
        n = (int)sizeof buf - 1;        /* abgeschnitten, aber nie ueberlesen */
    }
    uart_write_blocking(UART_ID, (const uint8_t *)buf, (size_t)n);
}

static void dwt_probe(void) {
    DEMCR |= DEMCR_TRCENA;
    DWT_CTRL |= DWT_CTRL_CYCCNTENA;
    DWT_CYCCNT = 0;
    /* Zwei Kriterien: das NOCYCCNT-Bit UND ob der Zaehler wirklich laeuft. */
    uint32_t a = DWT_CYCCNT;
    busy_wait_us(100);
    uint32_t b = DWT_CYCCNT;
    dwt_available = !(DWT_CTRL & DWT_CTRL_NOCYCCNT) && (b != a);
}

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
static void phase(uint pin, uint32_t us, void (*work)(void)) {
    absolute_time_t end = delayed_by_us(get_absolute_time(), us);
    gpio_put(pin, 1);
    do { work(); } while (!time_reached(end));
    gpio_put(pin, 0);
}

int main(void) {
    set_sys_clock_khz(RIG_SYS_CLK_KHZ, true);

    uart_init(UART_ID, UART_BAUD);
    gpio_set_function(UART_TX_PIN, GPIO_FUNC_UART);
    gpio_set_function(UART_RX_PIN, GPIO_FUNC_UART);
    uart_set_format(UART_ID, 8, 1, UART_PARITY_NONE);
    uart_set_hw_flow(UART_ID, false, false);

    const uint pins[] = { PIN_WINDOW, PIN_FORWARD, PIN_BACKWARD, PIN_OPTIM };
    for (unsigned i = 0; i < count_of(pins); i++) {
        gpio_init(pins[i]);
        gpio_set_dir(pins[i], GPIO_OUT);
        gpio_put(pins[i], 0);
    }

#ifdef PICO_DEFAULT_LED_PIN
    /* Kurzer Lebenszeichen-Blitz beim Start, danach bleibt die LED AUS.
     *
     * Am 2026-09-01 auf dem Pico 1 ausgemessen: die Onboard-LED zieht 2,63 mA
     * und verschiebt die Energie je Marker-Fenster um 10,5 %. Im Trace sieht
     * das aus wie Streuung, ist aber eine bimodale Verteilung. Jeder
     * Verbraucher, der unabhaengig von den Messfenstern schaltet, verfaelscht
     * die mJ/Step -- deshalb hier nur einmal beim Boot. Gleiches gilt fuer
     * die Benchmark-Firmware aus #419. */
    gpio_init(PICO_DEFAULT_LED_PIN);
    gpio_set_dir(PICO_DEFAULT_LED_PIN, GPIO_OUT);
    gpio_put(PICO_DEFAULT_LED_PIN, 1);
    sleep_ms(200);
    gpio_put(PICO_DEFAULT_LED_PIN, 0);
#endif

    dwt_probe();

    /* Zwei getrennte Zeilen -- zusammen passten sie nicht in einen Puffer. */
    uart_emit("boot,rig_selftest,chip=%s,work=" WORK_NAME
              ",sys_clk_khz=%u,dwt_cyccnt=%s\r\n",
#if PICO_RP2350
              "rp2350",
#else
              "rp2040",
#endif
              (unsigned)(clock_get_hz(clk_sys) / 1000u),
              dwt_available ? "yes" : "no");
    uart_emit("spec,steps_per_window=%d,forward_us=%d,backward_us=%d,"
              "optim_us=%d,idle_ms=%d,"
              "markers=D0:window|D1:forward|D2:backward|D3:optim\r\n",
              STEPS_PER_WINDOW, FORWARD_US, BACKWARD_US, OPTIM_US, IDLE_MS);

    uint32_t window = 0;

    while (true) {
        uint32_t c0 = dwt_available ? DWT_CYCCNT : 0u;
        absolute_time_t t0 = get_absolute_time();

        gpio_put(PIN_WINDOW, 1);
        for (int s = 0; s < STEPS_PER_WINDOW; s++) {
            phase(PIN_FORWARD,  FORWARD_US,  WORK_FN);
            phase(PIN_BACKWARD, BACKWARD_US, WORK_FN);
            phase(PIN_OPTIM,    OPTIM_US,    WORK_FN);
        }
        gpio_put(PIN_WINDOW, 0);

        uint32_t cyc = dwt_available ? (DWT_CYCCNT - c0) : 0u;
        int64_t us = absolute_time_diff_us(t0, get_absolute_time());

        /* UART erst NACH dem Fenster senden. Die Uebertragung kostet Strom
         * und wuerde sonst in das gemessene Fenster fallen. */
        uart_emit("win,%lu,%d,%lld,%lu\r\n",
                  (unsigned long)window++, STEPS_PER_WINDOW,
                  (long long)us, (unsigned long)cyc);

        sleep_ms(IDLE_MS);
    }
}
