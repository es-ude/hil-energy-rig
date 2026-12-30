# Interface firmware <-> measurement rig

Contract between a firmware on the DUT and the rig, as of v0.5.0
(2026-10-09). The reference on the firmware side is `firmware/rig_marker/`,
used by `firmware/rig_selftest.c`; on the host side it is `rig/uart.py`
(records, control events) and `rig/run.py` (sequence). Design and rationale:
`docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md`.

The rig is generic: it knows no roles and no application model. The
firmware drives up to eight equivalent signals, starts and ends the
measurement over UART, and the host measures current and signals within that
span. What a signal means is decided solely by whoever writes the firmware.

Firmware built against an older `rig_marker` (spec line with
`chan=` or `markers=`) is rejected and must be rebuilt.

## 1. Signals

`signal n` is on GPIO `pin_d0 + n` (default `pin_d0 = 2`) and on the
PPK2 logic channel `Dn`. The names `signal 0` .. `signal 7` are assigned by the host;
the firmware only reports which signals it drives (`signals=`, §3).

| Signal   | PPK2 | GPIO (default) | Pico pin |
|----------|------|----------------|----------|
| signal 0 | D0   | GP2            | 4        |
| signal 1 | D1   | GP3            | 5        |
| signal 2 | D2   | GP4            | 6        |
| signal 3 | D3   | GP5            | 7        |
| --       | --   | GND            | 8 (ground, NOT D4 -- do not count it) |
| signal 4 | D4   | GP6            | 9        |
| signal 5 | D5   | GP7            | 10       |
| signal 6 | D6   | GP8            | 11       |
| signal 7 | D7   | GP9            | 12       |
| GND      | GND  | GND            | 3        |
| VCC      | VCC  | 3V3            | 36 (level reference, **mandatory**) |

The actual wiring of each rig is in the registry
(`/srv/rig/registry/rigs.toml`, `logic_map = { d0 = "GP2", ... }`) and is written to
every result (`meta.toml`, `[signals."signal n"]` with `ppk2`,
`gpio`, `driven`). Wiring in detail: `WIRING.md`.

The host measures every signal the same way (`channels.csv`, §5): edges, complete
high pulses, their duration, energy and current, duty cycle, first and last edge.

Rules:

1. **Set before the activity begins; clear after it ends.** The
   measured offset between signal edge and current step is 30 us,
   i.e. three samples.
2. **Shortest meaningful pulse: about 500 us** (50 samples, validated).
   Below that the energy per pulse becomes unreliable; the edges themselves are
   accurate to one sample (10 us).
3. **One line per activity, no binary encoding.** The host computes per
   signal; a code spread over several signals would be noise to it. Several
   signals in the same clock cycle are switched by `rig_signal_put` (one register write,
   no intermediate state).
4. **Many identical pulses instead of a single one.** `channels.csv` reports the
   median per pulse; jitter and individual outliers average out that way.
5. Call only from the main loop: on the RP2040 the access is
   read-modify-write, not safe against an ISR or the second core.

## 2. Non-negotiable: quiet on the rail

Every consumer that switches independently of the measured work
corrupts the energy. Measured on the Pico 1: the onboard LED draws 2.63 mA and
shifts the energy per pulse by 10.5 %. In the trace this looks like scatter,
but it is a bimodal distribution -- anyone who only looks at mean and
standard deviation mistakes it for noise.

* LED off during the measurement.
* **Do not send over UART during the span** if its energy matters:
  the transmission costs current and otherwise ends up in the integral.
  Send `!rig,start` before the measured work, `!rig,end` after it.
* Keep peripherals that must stay on constant instead of clocking them.

## 3. UART protocol

115200 8N1 on uart0 (GP0 = TX, GP1 = RX), line-based with `\r\n`.
Comma-separated records with a key as the first field:

    boot,<name>,chip=<rp2040|rp2350>,sys_clk_khz=<n>,dwt_cyccnt=<yes|no>[,<extra>]
    spec,config=<id>,signals=<n>|<n>|...[,<extra>]
    err,signals,<pin_d0|long>                   instead of spec, if the configuration is invalid
    !rig,start                                   start measurement
    !rig,end                                     end measurement

* **Every record of the library starts with `\r\n`** (boot, spec, err and the
  control lines). This ends any partial line -- a `printf` of the
  application without a line ending, a line cut off by the SWD halt, a
  garbage byte at power-on --, so every record stands on its own line.
  The host ignores empty lines.
* `chip=` is `rp2350` for both the Arm and the RISC-V build.
* `signals=` lists the signals the firmware drives, e.g. `0|1|4`;
  `none` for a pure current measurement. Names are never transmitted.
* `config=` is mandatory and must match the `config_id` of the manifest
  (a spec line without `config=` aborts the job), `chip` must match the `dut`
  of the rig and `sys_clk_khz` the nominal clock of the chip (150 MHz RP2350,
  125 MHz RP2040); every signal in `signals=` must be wired in the registry.
  Otherwise rig-run aborts the job -- the manifest is the submitter's
  claim, the banner is the self-report of the flashed firmware.
* `err,signals,<reason>` instead of the spec line: `pin_d0` (outside 2..22:
  GP0/GP1 are the UART, signal 7 must not lie past GP29), `long`
  (`config_id` too long: the line would lose `signals=`). There are no other
  reasons: `signals` is an 8-bit mask, an invalid signal number
  cannot be represented. No pin is driven, the host aborts the job.
* A spec line with `chan=` / `markers=` and without `signals=` comes from an
  older `rig_marker`: "firmware built against an older rig_marker; rebuild".
* Every key appears at most once in `boot` and in `spec`. A
  duplicate key (such as `signals=none` from `extra_spec` after the
  library's `signals=`) aborts the job: otherwise the last value would apply.
* All other lines are application output. The host parser is
  tolerant: unknown lines are recorded (`uart.csv`), never
  discarded, control characters are filtered.
* Only lines with `!rig,` are reserved. A `boot` line counts only in
  the form of the record (`boot,<name>,...,chip=<c>,sys_clk_khz=<number>,...`),
  `spec,...` and `err,signals,...` only as the first such line after a
  fresh `boot` line. `rig_init` sends `boot` and `spec` directly
  one after the other, an application cannot write in between. Ordinary
  application output therefore includes `boot,stage2` and `err,i2c,nack` (never the
  form of a record) as well as `spec,sensor=ok` or a second spec line,
  as long as they are not the first such line after a fresh `boot` line.

### 3.1 Control events

A line is a control event if and only if, after cleaning
(control characters removed, whitespace trimmed at both ends), it reads **exactly**
`!rig,start` or `!rig,end`. Detection runs before the tolerant
parser. Everything else is ordinary output, is recorded and has
no effect:

| Line | Effect |
|---|---|
| `!rig,start`, `  !rig,start  ` | control event `start` |
| `!rig,end` | control event `end` |
| `x!rig,start`, `!rig,start,1`, `!rig,started`, `!RIG,START`, `log: !rig,end` | none (output) |

Lines starting with `!rig,` are reserved for the library; an
application does not write them itself, unless it wants exactly that event.

What the host does with an event depends on when it arrives:

| Situation | Effect |
|---|---|
| line received before rig-run flashes (old image, leftovers in the CDC buffer) | only recorded (phase `preflash`), never evaluated |
| control word after flashing, but before a fresh `boot` line | ignored |
| `start` after a fresh, valid banner | measurement begins |
| `start` after `boot`, but before the valid `spec` | job fails: "start before a valid spec line" |
| `end` before `start` | job fails: "end before start" |
| second `start` during the measurement | ignored, warning |
| `end` during the measurement | measurement ends, `end_reason = "end"` |
| `boot` record during the measurement (DUT reset) | warning, measurement continues, new banner is checked |
| `start = "boot"`: every `start` | ignored, the measurement begins at power-on |
| `start = "boot"`: spec line of the measured boot with timestamp after power-on + 5 s | not checked (`ignored:after BOOT_BANNER_S`), job fails due to the missing banner |
| everything after the end | only `uart.csv` (phase `post`) |

Every event is recorded with time, phase and effect in `uart.csv` (column
`event`) and, up to 100 of them, in `meta.toml` (`[[events]]`).

## 4. Firmware API (`firmware/rig_marker/`)

```c
typedef struct {
    const char *name, *config_id, *extra_boot, *extra_spec;
    uint32_t    sys_clk_khz;
    uint8_t     pin_d0;          /* signal n = GPIO pin_d0 + n = PPK2 Dn; 2..22 */
    uint8_t     signals;         /* bit n: firmware drives signal n; default 0xFF */
} rig_config_t;

void rig_init(const rig_config_t *cfg);           /* clock, UART, boot + spec lines, GPIOs low */
void rig_signal_set(uint8_t n, int level);        /* one signal */
void rig_signal_put(uint8_t mask, uint8_t value); /* several, ONE register write */
void rig_measure_start(void);                     /* emits \r\n!rig,start\r\n, once */
void rig_measure_end(void);                       /* emits \r\n!rig,end\r\n, once, only after start */
const char *rig_chip_name(void);
```

* `rig_init` sets the clock (if `sys_clk_khz != 0`), opens the UART,
  sends `boot` and `spec` and configures only the GPIOs of the bits in `signals`
  as outputs, low. Bits outside the mask are masked out by `rig_signal_set/put`:
  the library never touches pins the application uses otherwise.
* `rig_measure_start()` and `rig_measure_end()` each send at most once;
  a second `start` or an `end` before `start` sends nothing. The host
  still handles both cases (§3.1), because an application can also write the words
  itself.
* Firmware for `start = "boot"` (§5) also calls `rig_measure_start()` first
  and then `rig_measure_end()`: the host ignores the `start`, but without a
  preceding `rig_measure_start()`, `rig_measure_end()` sends nothing, and the
  span runs until `max_duration_s`.
* `extra_boot` / `extra_spec`: optional `key=value,...`, appended to the
  line; without CR/LF, without the library's keys (`chip`,
  `sys_clk_khz`, `dwt_cyccnt` and `config`, `signals` respectively) and without duplicate
  keys: the host rejects a banner with a duplicate key (§3).

Example: two signals, measurement around the actual work.

```c
#include "rig_marker.h"

int main(void) {
    rig_config_t cfg = {
        .name = "my_benchmark", .config_id = "my_benchmark",
        .sys_clk_khz = 150000, .pin_d0 = 2,
        .signals = 0x03,                          /* signal 0 and signal 1 */
    };
    rig_init(&cfg);
    prepare();                                    /* not measured */
    rig_measure_start();
    for (int i = 0; i < 100; i++) {
        rig_signal_set(0, 1); load(); rig_signal_set(0, 0);
        rig_signal_set(1, 1); compute(); rig_signal_set(1, 0);
    }
    rig_measure_end();
    for (;;) { }                                  /* nothing measured after this */
}
```

## 5. Job: manifest, sequence, results

A bundle is a directory with `manifest.toml` and the `.elf` it
names:

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "…"
config_id = "my_benchmark"          # must match the spec line

[rig]
dut = "rp2350"
# rig_id = "rig-b"                 # optional: a specific rig

[measurement]
max_duration_s = 120     # mandatory, number in [0.00001, 14400]; upper limit from measurement start
timeout_s      = 60      # mandatory, integer in (0, 3600]; rig-run start until measurement start
# start        = "uart"  # optional: "uart" (default) | "boot"
```

**The architecture follows the ELF.** An RP2350 rig takes Arm (Cortex-M33,
`PICO_PLATFORM=rp2350-arm-s`) and RISC-V (Hazard3, `rp2350-riscv`) firmware,
job by job in any order; the manifest says `dut = "rp2350"` for both. The ELF
header decides which architecture it is, and `meta.toml` records it as `arch`
(`arm` or `riscv`). The other targets run Arm only; `rigctl submit` refuses a
wrong one, e.g. `elf is riscv, rp2040 runs arm only`. Build RISC-V firmware in
a build directory of its own (`-DPICO_PLATFORM=rp2350-riscv
-DPICO_BOARD=pico2`); CMake cannot switch the platform of an existing one.
RISC-V has not been tested on a rig yet.

Boot path: after a power-on reset the RP2350 bootrom always starts on Arm.
With a RISC-V image in flash it then switches and reboots, which takes about
1 ms. With `start = "uart"` this falls into the 1.0 s settle after power-on;
with `start = "boot"` it is part of the measured startup.

Keys of earlier versions (`repeats`, `seconds_per_repeat`, `profile`,
`n_steps`) and any unknown key in `[measurement]` are rejected with a
message. The span covers at most `floor(max_duration_s *
100 000)` samples, so it is never longer than `max_duration_s`; less than
one sample period (`0.00001` s) is rejected.

Sequence with `start = "uart"`: power on, detect chip, flash, the
firmware boots and sends `boot`/`spec`, then `!rig,start` -- from here on it
is measured. The measurement ends with `!rig,end` or after `max_duration_s`
(sample-exact), whichever comes first. `timeout_s` covers everything up to
the measurement start (power, flashing, booting, waiting for `start`); if no
`start` arrives by then, the job fails. Afterwards the DUT is unpowered and the rig
is free.

With `start = "boot"`, rig-run first checks the banner of the
unmeasured run after flashing, then powers off and on again; the measurement begins at
power-on, the boot process is part of the span. The banner of this run must
arrive within 5 s; what counts is the timestamp of the spec line, not when it
was read. `!rig,start` is ignored, `!rig,end` ends the measurement;
the firmware still calls `rig_measure_start()` first, otherwise
`rig_measure_end()` sends nothing (§4).

Results under `<job>/results/`:

| File | Content |
|---|---|
| `trace_current_uA.npy`, `trace_bits.npy` | the span: float32 uA and uint8 bits (bit n = `signal n`), 100 kS/s |
| `channels.csv` | schema 2, one row each for `signal 0` .. `signal 7` and `total` |
| `uart.csv` | `phase,t,line,event`; phases `preflash`, `pre`, `measure`, `post` |
| `meta.toml` | provenance, `arch`, `start_mode`, `end_reason`, `job_status`, `measurement_start/_end`, `duration_s`, `energy_uJ`, `i_mean_uA`, `stream_gap_ms`, events |
| `run.log` | log of the run |

`channels.csv`: `schema, signal, driven, edges, n_high, t_high_us,
t_high_total_us, e_high_uJ, e_high_total_uJ, i_high_uA, duty_pct,
t_first_rise_us, t_last_fall_us, e_high_median_approx` (last column).
Times are relative to the measurement start; `t_high_us` / `e_high_uJ` are medians over
the complete high pulses (pulses cut off at the edges of the span
do not count). Row `total`: `e_high_total_uJ` = energy of the span,
`t_high_total_us` = duration, `i_high_uA` = mean current. A driven
signal without edges is a hint, not an error. The energy is
`3.3 V * sum(I) * 10 us`.

The medians of the pulse duration are always exact. The energy median is exact up to
10^7 high pulses per signal; above that the signal switches to a
logarithmic histogram (64 bins per decade, 1e-6 .. 1e9 uJ, memory per
signal bounded), its `e_high_uJ` is then accurate to one bin width (about
3.7 %) and `e_high_median_approx = yes` (otherwise `no`). The histogram
clamps medians below 1e-6 uJ to 0. Sums and durations remain exact in both
cases.

## 6. Time base and accuracy

The PPK2 samples at a fixed 100 kS/s and provides no timestamps per sample.
The host timestamps every raw block read from the PPK2 and every UART line with
the same monotonic clock. From the blocks it estimates the offset of the
sample stream (lower envelope over +-2 s around the event: every sample was
captured before it was read) and converts the receive time of a control event,
minus the transmission time of the line (~1.1 ms at 115200 Bd), into a
sample index. The cut waits until this sample has arrived; only
if that does not happen within 1 s is it clamped (`start_cut_clamped_ms` /
`end_cut_clamped_ms` in `meta.toml`, `rigctl check` reports it).

**Error budget of a UART cut (two-sided):**

| Component | Direction | Order of magnitude |
|---|---|---|
| CDC latency of the probe for the line | cut too late | typ. 1..10 ms |
| minimum read latency of the PPK2, contained in the envelope | cut too early | a few ms |
| residual error from the granularity of the raw blocks | both | a few ms |
| drift PPK2 vs. host within the window | both | <= 100 ppm * 2 s = 0.2 ms |

Expected: a few milliseconds. Measured with the self-test (RP2040 and
RP2350): it raises its first edge exactly 50 ms after `!rig,start`
and sends `!rig,end` exactly 50 ms after its last edge; `rigctl
selftest` derives the cut errors from this and fails outside of
+-20 ms:

    sync_start_error_ms = 50 - t_first_rise_ms
    sync_end_error_ms   = (duration_ms - t_last_fall_ms) - 50

`t_first_rise_ms` is the earliest first edge, `t_last_fall_ms` the latest
last edge over all signals (`channels.csv`), `duration_ms` the duration of the
span. Positive means: the cut is too late.

**Measured** (2026-10-10, v0.5.0, `rigctl selftest --runs 5`, two rounds per
rig, 40 jobs, spans of 2 s):

| DUT | Rigs | Jobs | `sync_start_error_ms` | `sync_end_error_ms` | `stream_gap_ms` (absolute, max.) |
|---|---|---|---|---|---|
| RP2040 | rig-a (Pico), rig-c (Pico W) | 20 | -3.2 .. -2.0 | -3.1 .. -0.2 | 0.17 |
| RP2350 | rig-b (Pico 2), rig-d (Pico 2 W) | 20 | -3.1 .. -1.9 | -3.1 .. -0.1 | 0.06 |

So both cuts are 0.1 to 3.2 ms too early, the same on both chips
and well within +-20 ms; no cut was clamped. The sign
matches the table above: the minimum read latency of the PPK2 (cut too early)
outweighs the CDC latency of the probe.

Over long spans (3900 s, `examples/rig_no_end`, rig-a and rig-b),
`stream_gap_ms` was -25 and -37 ms, i.e. 6 to 9 ppm -- clock drift between
PPK2 and host, not sample loss: all 39 000 pulses were counted, and the
last edge lay within about 1 ppm of where the DUT's clock
predicts it.

What remains unaffected by this:

* The end after `max_duration_s` is sample-exact.
* Edges within the span are sample-exact (10 us); the UART cut
  only affects the totals of the span (energy, duration, row `total`).
* Anyone who needs a sample-exact span drives a signal of their own for the
  duration of the work and evaluates its edges (`channels.csv`). No signal
  is reserved for this.

Lost samples (USB) increase the offset: `meta.toml` contains
`stream_gap_ms` (offset at the end minus offset at the start, signed;
the offset at the end applies at the time of the end cut),
`rigctl check` fails if `|stream_gap_ms|` exceeds
`max(20 ms, 100 ppm * duration)`, and likewise if the span was ended by the
wall-clock emergency stop (`max_duration_s + 2 s`)
(`ended_by_wall_clock = true`: the sample stream has lost samples). Gaps
below a few milliseconds cannot be resolved this way.
The offset at the end is the lower minimum over `±SYNC_WINDOW_S` (2 s) around the
end cut: a sample loss within roughly the last window before the end cut
(and with the wall-clock emergency stop) is therefore underestimated, `stream_gap_ms` is
only a lower bound there.

## 7. Cycle counter

The firmware reports in the boot banner whether the DWT cycle counter is
running (`dwt_cyccnt=`). On the **RP2350 (Arm) available and reliable**, read directly from
the running chip:

    DWT_CTRL = 0x40000001   NOCYCCNT (Bit 25) = 0, CYCCNTENA (Bit 0) = 1

Cross-check against the PPK2 signals: 7502524 cycles over 50017 us give
150.00 MHz, exactly the reported system clock. Pulse and DWT duration differ by
**0.0060 %** -- two independent time bases that
confirm each other.

Activation (Arm only, see below for RISC-V):

    DEMCR    |= (1 << 24);   /* TRCENA    */
    DWT_CTRL |= (1 << 0);    /* CYCCNTENA */
    DWT_CYCCNT = 0;

Use addresses instead of the CMSIS struct (0xE000EDFC, 0xE0001000, 0xE0001004):
the DWT definitions differ between ARMv6-M and ARMv8-M, the
addresses do not.

**RP2350 RISC-V: `mcycle`.** Hazard3 has no DWT, and any load or store to the
addresses above bus-faults there. The cycle source is the CSR `mcycle`. The
bootrom leaves it inhibited; `rig_init` enables it by clearing
`mcountinhibit.CY` (`csrci 0x320, 1`). The banner reports `dwt_cyccnt=no`.
`mcountinhibit` and `mcycle` are per hart, and `rig_init` enables the counter
only on the core that calls it: code timed on core 1 reads an inhibited
counter unless core 1 clears its own `mcountinhibit.CY` with the same
instruction. Not yet checked on hardware.

**Open: the RP2040.** ARMv6-M architecturally does not provide a cycle counter,
but this has not been measured here. If the RP2040 reports `dwt_cyccnt=no`, a
cycle measurement on the RP2040 needs another source -- SysTick or the
system timer.
