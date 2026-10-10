/*
 * bench_crc32 -- a complete benchmark: energy and time of two CRC-32
 * implementations over the same 4 KiB buffer, measured in one job.
 *
 *   signal 0  crc32_bitwise(): one bit per step, no table
 *   signal 1  crc32_table():   one byte per step, 1 KiB lookup table
 *   signal 2  idle window: sleep with the same length every round, so the
 *             host can subtract the baseline (current that flows anyway)
 *
 * Time structure (all points absolute via sleep_until, nothing accumulates):
 *
 *   rig_init | 100 ms | start | 50 ms | ROUNDS rounds of ROUND_MS | 50 ms | end
 *   (span = 50 + 100 * 10 + 50 ms = 1.1 s)
 *
 *   round k starts at t_start + 50 ms + k * ROUND_MS:
 *     +0 ms  signal 0 high, bitwise CRC, signal 0 low
 *     +4 ms  signal 1 high, table CRC,   signal 1 low
 *     +6 ms  signal 2 high, sleep IDLE_US, signal 2 low
 *
 * Why it is built like this (README "Rules for reliable measurements"):
 *   * Each variant has its own signal, so channels.csv reports duration and
 *     energy per call (median over ROUNDS complete pulses) without any
 *     current threshold.
 *   * Both variants run interleaved in the same job: repeats within a job
 *     scatter about ten times less than separate jobs, and slow drift hits
 *     both equally.
 *   * No UART traffic inside the span; the buffer, the table and a check that
 *     both implementations agree are prepared before rig_init, the result is
 *     reported in the spec line (crc_ok=1).
 *
 * Evaluate with examples/bench_crc32_report.py <results>/channels.csv.
 */

#include <stdint.h>
#include <stddef.h>

#include "pico/stdlib.h"

#include "rig_marker.h"

#define PRE_START_MS 100     /* rig_init -> start */
#define SYNC_GAP_MS   50     /* start -> first round, last round -> end */
#define ROUNDS       100
#define ROUND_MS      10
#define OFF_TABLE_MS   4     /* table CRC starts 4 ms into the round */
#define OFF_IDLE_MS    6     /* idle window starts 6 ms into the round */
#define IDLE_US     1000
#define BUF_LEN     4096

#define SIG_BITWISE 0
#define SIG_TABLE   1
#define SIG_IDLE    2

#define STR_(x) #x
#define STR(x) STR_(x)
#define SPEC_COMMON "buf_bytes=" STR(BUF_LEN) ",rounds=" STR(ROUNDS) \
                    ",round_ms=" STR(ROUND_MS) ",idle_us=" STR(IDLE_US)

static uint8_t buf[BUF_LEN];
static uint32_t table[256];
static volatile uint32_t sink;   /* keeps the compiler from dropping the work */

static uint32_t crc32_bitwise(const uint8_t *p, size_t n) {
    uint32_t crc = 0xFFFFFFFFu;
    while (n--) {
        crc ^= *p++;
        for (int b = 0; b < 8; b++)
            crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
    }
    return ~crc;
}

static void crc32_table_init(void) {
    for (uint32_t i = 0; i < 256; i++) {
        uint32_t c = i;
        for (int b = 0; b < 8; b++)
            c = (c >> 1) ^ (0xEDB88320u & (0u - (c & 1u)));
        table[i] = c;
    }
}

static uint32_t crc32_table(const uint8_t *p, size_t n) {
    uint32_t crc = 0xFFFFFFFFu;
    while (n--)
        crc = (crc >> 8) ^ table[(crc ^ *p++) & 0xFFu];
    return ~crc;
}

int main(void) {
    /* Everything that is not the measured work happens before rig_init. */
    uint32_t x = 12345u;
    for (size_t i = 0; i < BUF_LEN; i++) {
        x = x * 1664525u + 1013904223u;
        buf[i] = (uint8_t)(x >> 24);
    }
    crc32_table_init();
    int ok = crc32_bitwise(buf, BUF_LEN) == crc32_table(buf, BUF_LEN);

    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "bench_crc32";
    cfg.config_id = "bench_crc32";
    cfg.extra_spec = ok ? SPEC_COMMON ",crc_ok=1" : SPEC_COMMON ",crc_ok=0";
    cfg.signals = (1u << SIG_BITWISE) | (1u << SIG_TABLE) | (1u << SIG_IDLE);
    rig_init(&cfg);

    absolute_time_t t_start = delayed_by_ms(get_absolute_time(), PRE_START_MS);
    sleep_until(t_start);
    rig_measure_start();

    absolute_time_t round = delayed_by_ms(t_start, SYNC_GAP_MS);
    for (int k = 0; k < ROUNDS; k++) {
        sleep_until(round);
        rig_signal_set(SIG_BITWISE, 1);
        sink = crc32_bitwise(buf, BUF_LEN);
        rig_signal_set(SIG_BITWISE, 0);

        sleep_until(delayed_by_ms(round, OFF_TABLE_MS));
        rig_signal_set(SIG_TABLE, 1);
        sink = crc32_table(buf, BUF_LEN);
        rig_signal_set(SIG_TABLE, 0);

        sleep_until(delayed_by_ms(round, OFF_IDLE_MS));
        rig_signal_set(SIG_IDLE, 1);
        sleep_us(IDLE_US);
        rig_signal_set(SIG_IDLE, 0);

        round = delayed_by_ms(round, ROUND_MS);
    }
    /* round is now the end of the last round's slot. */
    sleep_until(delayed_by_ms(round, SYNC_GAP_MS));
    rig_measure_end();

    while (true) {
        sleep_ms(1000);
    }
}
