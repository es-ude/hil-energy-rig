/* Pico backend of the rig_marker hardware seam: RP2040 and RP2350. */
#include "rig_hw.h"

#include "hardware/clocks.h"
#include "hardware/gpio.h"
#include "hardware/uart.h"
#include "pico/stdlib.h"

#define UART_ID     uart0
#define UART_TX_PIN 0
#define UART_RX_PIN 1
#define UART_BAUD   115200

/* Absolute addresses instead of the CMSIS structs: the DWT definitions differ
 * between ARMv6-M and ARMv8-M, the addresses do not (INTERFACE-419.md §4). */
#define DEMCR       (*(volatile uint32_t *)0xE000EDFCu)
#define DWT_CTRL    (*(volatile uint32_t *)0xE0001000u)
#define DWT_CYCCNT  (*(volatile uint32_t *)0xE0001004u)
#define DEMCR_TRCENA       (1u << 24)
#define DWT_CTRL_NOCYCCNT  (1u << 25)   /* 1 = no cycle counter present */
#define DWT_CTRL_CYCCNTENA (1u << 0)

static int g_dwt;

static void dwt_probe(void) {
    DEMCR |= DEMCR_TRCENA;
    DWT_CTRL |= DWT_CTRL_CYCCNTENA;
    DWT_CYCCNT = 0;
    /* Two criteria: the NOCYCCNT bit AND whether the counter really runs. */
    uint32_t a = DWT_CYCCNT;
    busy_wait_us(100);
    uint32_t b = DWT_CYCCNT;
    g_dwt = !(DWT_CTRL & DWT_CTRL_NOCYCCNT) && (b != a);
}

void rig_hw_init(const rig_config_t *cfg) {
    if (cfg->sys_clk_khz) {
        set_sys_clock_khz(cfg->sys_clk_khz, true);
    }
    uart_init(UART_ID, UART_BAUD);
    gpio_set_function(UART_TX_PIN, GPIO_FUNC_UART);
    gpio_set_function(UART_RX_PIN, GPIO_FUNC_UART);
    uart_set_format(UART_ID, 8, 1, UART_PARITY_NONE);
    uart_set_hw_flow(UART_ID, false, false);

#ifdef PICO_DEFAULT_LED_PIN
    /* One 200 ms sign of life, then off for good: measured on the Pico 1 on
     * 2026-09-01 the onboard LED draws 2.63 mA and shifts the energy per
     * marker window by 10.5 %. In the trace that looks like scatter but is a
     * bimodal distribution -- every consumer that switches independently of
     * the measurement windows corrupts the mJ/step. */
    gpio_init(PICO_DEFAULT_LED_PIN);
    gpio_set_dir(PICO_DEFAULT_LED_PIN, GPIO_OUT);
    gpio_put(PICO_DEFAULT_LED_PIN, 1);
    sleep_ms(200);
    gpio_put(PICO_DEFAULT_LED_PIN, 0);
#endif
    dwt_probe();
}

static uint8_t g_pin_d0;

void rig_hw_chan_init(uint8_t pin_d0) {
    uint32_t m = 0xFFu << pin_d0;          /* rig_init checked pin_d0 <= 22 */
    g_pin_d0 = pin_d0;
    gpio_init_mask(m);
    gpio_clr_mask(m);
    gpio_set_dir_out_masked(m);
}

/* One write to GPIO_OUT: every channel in mask switches in the same cycle. */
void rig_hw_chan_put(uint8_t mask, uint8_t value) {
    gpio_put_masked((uint32_t)mask << g_pin_d0, (uint32_t)value << g_pin_d0);
}
uint64_t rig_hw_now_us(void) { return time_us_64(); }
uint32_t rig_hw_cycles(void) { return g_dwt ? DWT_CYCCNT : 0u; }
int rig_hw_dwt_available(void) { return g_dwt; }
uint32_t rig_hw_sys_clk_khz(void) { return clock_get_hz(clk_sys) / 1000u; }

const char *rig_hw_chip_name(void) {
#if PICO_RP2350
    return "rp2350";
#else
    return "rp2040";
#endif
}

void rig_hw_uart_write(const char *buf, size_t n) {
    uart_write_blocking(UART_ID, (const uint8_t *)buf, n);
}
