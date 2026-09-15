# Benchmark firmware for the energy rig — marker library, ODT hook, HAR example

Status: Part 1 released as odt-energy-rig v0.2.1 (2026-09-07); Part 2 merged
into OnDeviceTraining develop as 09e36f9b1859 (issues #429/#432, PRs #431/#434),
API identical to §4; §5.3 amended 2026-09-07 with the mean-gradient scale ODT
applies before the optimizer step. Design approved in conversation 2026-09-06; adversarial review (Codex,
plan mode) done the same day, three findings folded in (§3.1 channel numbers,
§5.3/§6 occurrence counts per phase, §6.3 cycle formula).
Scope: three repositories. Issues: odt-energy-rig #17 (library), #10 (energy.csv
layout), es-ude/OnDeviceTraining #419 (benchmark target).

## 1. Goal

Measure mJ and cycles per training step of the OnDeviceTraining (ODT) HAR
classifier on the Pico 2 through the existing rig (`rigctl submit` → `rigd` →
`rig-run` → `results/energy.csv`), FLOAT32 first, SYM@8 second, with a
machine-checkable verdict instead of eyeballing. Everything the firmware side
needs to talk to the rig is one small C library, so a future benchmark (KWS,
MNIST) is a new example, not a new integration.

Non-goals: streaming datasets to the MCU, per-layer or per-matmul markers,
RP2040 support of the example (the library supports it; the example targets
the Pico 2 only), Slurm.

## 2. Components and repositories

| # | Piece | Repo / path | Depends on |
|---|-------|-------------|------------|
| 1 | `rig_marker` library | odt-energy-rig `firmware/rig_marker/` | pico-sdk (pico backend), libc only (host backend) |
| 2 | Phase hook | OnDeviceTraining `src/common/OdtHook.h` + call sites | nothing |
| 3 | HAR benchmark example, `PICO2` preset, subset generator | OnDeviceTraining-base-project | 1 (FetchContent), 2 (hook API) |
| 4 | Parser fields, `energy.csv` schema 2, `rigctl check` | odt-energy-rig `rig/` | nothing |

Dependency direction is one way: the base project consumes the library and
the hook; the rig repo knows neither ODT nor the base project. The firmware
talks to the rig only through GPIO markers and UART lines (INTERFACE-419.md).

Work order: 1 and 4 (rig repo) and 2 (ODT) are independent; 3 needs 1 and 2
released (a git tag of odt-energy-rig, a merged ODT PR); the hardware run needs
all four.

## 3. `rig_marker` library (odt-energy-rig)

Files: `firmware/rig_marker/rig_marker.h`, `rig_marker_pico.c`,
`rig_marker_host.c`, `CMakeLists.txt` (target `rig_marker`, INTERFACE include
dir, backend chosen by `PICO_SDK_PATH`/`PICO_BOARD` being defined:
pico backend, else host backend). `firmware/rig_selftest.c` is rewritten on
top of it, keeping its timing constants and UART records byte-identical for the
existing `boot`/`spec`/`win` fields, so `rigctl selftest` validates the
library on every run.

### 3.1 API

```c
typedef enum { RIG_FORWARD = 0, RIG_BACKWARD = 1, RIG_OPTIM = 2 } rig_phase_t;

typedef struct {
    const char *name;        /* boot line: firmware name, e.g. "har_benchmark" */
    const char *config_id;   /* spec line: "har_float32", "har_sym8", "rig_selftest" */
    uint32_t    sys_clk_khz; /* rig_init calls set_sys_clock_khz(sys_clk_khz, true) */
    uint8_t     pin_window, pin_forward, pin_backward, pin_optim;  /* GPIOs, defaults 2,3,4,5 */
    uint8_t     d_window, d_forward, d_backward, d_optim;          /* PPK2 logic channels, defaults 0,1,2,3 */
    uint16_t    steps_per_window;
    uint16_t    batch;       /* forward/backward passes per optimizer step; 1 for the selftest */
} rig_config_t;

#define RIG_CONFIG_DEFAULTS { .sys_clk_khz = RIG_DEFAULT_SYS_CLK_KHZ, \
        .pin_window = 2, .pin_forward = 3, .pin_backward = 4, .pin_optim = 5, \
        .d_window = 0, .d_forward = 1, .d_backward = 2, .d_optim = 3, .batch = 1 }

void rig_init(const rig_config_t *cfg);
void rig_window_begin(void);
void rig_window_end(float loss);          /* NaN when the firmware has no loss */
void rig_phase_begin(rig_phase_t p);
void rig_phase_end(rig_phase_t p);
void rig_set_epoch(uint32_t epoch, uint32_t step);   /* reported by the next win line */
const char *rig_chip_name(void);          /* "rp2350" | "rp2040" */
```

`RIG_DEFAULT_SYS_CLK_KHZ` is 150000 on RP2350 and 125000 on RP2040
(`PICO_RP2350`), matching `EXPECTED_SYS_CLK_KHZ` in `rig/run.py`.

### 3.2 Behaviour

`rig_init`: system clock; the four marker pins as outputs, driven low; UART0
115200 8N1 on GP0/GP1; on boards with `PICO_DEFAULT_LED_PIN` one 200 ms flash,
then off for good; DWT cycle counter enabled and probed (RP2350 yes, RP2040
reports `dwt_cyccnt=no`, cycle fields are then 0); then the two records:

```
boot,<name>,chip=<rp2350|rp2040>,sys_clk_khz=<n>,dwt_cyccnt=<yes|no>
spec,steps_per_window=<N>,batch=<B>,config=<config_id>,markers=D0:window|D1:forward|D2:backward|D3:optim
```

Marker channel numbers in `markers=` come from `d_*` in the config, never
from the pin numbers: which PPK2 channel a GPIO lands on is a wiring fact,
not arithmetic. The rig cross-checks `markers=` against the registry's
`logic_map` (existing check in `run.py`: a marker on a channel with no wire
is a `RunError`); a `d_*` value that contradicts the actual wiring shows up
there or as a phase with zero occurrences in `rigctl check`.

`batch` is contractual, not informational: it tells the host how many
forward and backward occurrences to expect per step (§6.2, §6.3).

`rig_window_begin`: latch `t0` (`get_absolute_time`) and `DWT_CYCCNT`, zero
the three per-phase cycle accumulators, `gpio_put(pin_window, 1)`.

`rig_phase_begin(p)`: `gpio_put(pin, 1)`, latch cycle counter for `p`.
`rig_phase_end(p)`: `gpio_put(pin, 0)`, add elapsed cycles to accumulator `p`.
Nested or overlapping phases are the caller's mistake; the library does not
check them (no branches inside a window beyond the GPIO write).

`rig_window_end(loss)`: `gpio_put(pin_window, 0)` first, then (UART only after
D0 is low, INTERFACE-419.md §2):

```
win,<nr>,<steps>,<us>,<cyc>,fwd_cyc=<n>,bwd_cyc=<n>,opt_cyc=<n>,epoch=<e>,step=<s>,loss=<f>
```

The first four fields are the existing positional `win` record (unchanged, so
old parsers and old CSVs keep working); the rest are `key=value` fields the
tolerant host parser picks up by name. `<cyc>` is the whole window,
`fwd_cyc` etc. the per-phase sums over the window (over all
`steps × batch` forward/backward occurrences and `steps` optimizer
occurrences), `epoch`/`step` whatever
`rig_set_epoch` last set, `loss` printed with `%.6g` (`nan` allowed).
`<nr>` counts windows since boot.

Formatting uses a static 160-byte buffer and `snprintf`; the selftest's two
separate boot/spec lines stay separate for the same buffer reason.

Host backend: markers are no-ops, records go to `stdout`, `us` from
`clock_gettime(CLOCK_MONOTONIC)`, cycles 0 and `dwt_cyccnt=no`,
`chip=host`. The rig never sees a host build; it exists so base-project
examples run under `HOST-Debug`.

### 3.3 Rules the library enforces vs. rules the caller keeps

Enforced: UART strictly outside windows; LED off; one wire per phase, no
binary coding; marker set before, cleared after the phase (the caller's
begin/end calls are the phase boundaries by definition).

Caller's duty (documented in the header): no peripheral switching inside a
window, phases of at least ~500 us, N identical steps per window, only the
six phase events wired to markers.

## 4. Phase hook in OnDeviceTraining

`src/common/include/OdtHook.h`:

```c
typedef enum {
    ODT_EVENT_FORWARD_BEGIN, ODT_EVENT_FORWARD_END,
    ODT_EVENT_BACKWARD_BEGIN, ODT_EVENT_BACKWARD_END,
    ODT_EVENT_OPTIMIZER_BEGIN, ODT_EVENT_OPTIMIZER_END,
} odtEvent_t;
typedef void (*odtHookFn_t)(void *ctx, odtEvent_t event);
void odtHookSet(odtHookFn_t fn, void *ctx);   /* NULL disables; the default */
void odtHookFire(odtEvent_t event);           /* internal: if (fn) fn(ctx, event) */
```

Call sites, exactly six: `calculateGradsSequential` around the forward pass
and around the backward pass (loss backward included in BACKWARD);
`optimizer->step` in `trainingRun`'s step call and in whatever public
function an example uses to step the optimizer (the example in §5 calls the
optimizer through the public API, so the hook must sit inside that call, not
in `trainingRun`). `tracedGrads` fires the same events so the traced path is
not silently different.

Cost when unset: one load and one branch per event, six per step. No
per-layer events in this change; the header documents that events shorter
than ~500 us are for latency profiling, never for energy markers.

Deliverable: an ODT issue ("generic phase hook for external profilers, #419
precondition") and a PR with a unit test asserting the six events fire in
order for one `calculateGradsSequential` + step, and none when unset.

## 5. HAR benchmark example (base project)

### 5.1 Build

- `CMakePresets.json`: `PICO2` configure/build preset (`PICO_BOARD pico2`,
  `ODT_TARGET PICO2`), mirrored in `build_targets.cmake`, `pico_pre.cmake`,
  `pico_post.cmake` (target file `pico2.cmake`). `PICO2_W` stays.
- `FetchContent` of `rig_marker` from
  `https://github.com/LeoBuron/odt-energy-rig`, `GIT_TAG` = a release tag,
  sparse to `firmware/rig_marker` if the CMake version allows, else full
  clone; declared only when `ODT_PICO_PLATFORM` or `ODT_HOST_PLATFORM` (host
  backend), linked to the example target.
- Cache variable `ODT_BENCH_SYM_BITS` (default 0 = FLOAT32; 8 = SYM@8),
  passed as a compile definition. Build both variants into differently named
  elfs: `har_benchmark_float32.elf`, `har_benchmark_sym8.elf`.
- Cache variable `ODT_BENCH_STEPS_PER_WINDOW` (default 10).

### 5.2 Data

`src/examples/data/har_subset.py` reads the `.npy` files produced by ODT's
`examples/har_classifier/prepare_data.py` (path given on the command line)
and writes `src/examples/data/har_subset.h`: `HAR_SUBSET_N` (default 64)
samples `const float HAR_X[N][9][128]` (295 KB in flash at N=64), labels
`const uint8_t HAR_Y[N]`, plus the per-channel normalization already applied.
Samples are the first N of the training split after a fixed-seed shuffle
(seed recorded in the header comment). The header is committed so a build
needs no Python.

Access in the example only through `size_t sampleCount(void)` and
`const float *getSample(size_t i, uint8_t *label)`. This is the seam for a
later bigger dataset (int8 inputs in flash or streaming); nothing else in the
example may touch `HAR_X` directly.

### 5.3 Training loop

`src/examples/har_benchmark.c`:

1. `init()` (platform layer), then `rig_init` with `name="har_benchmark"`,
   `config_id` = `"har_float32"` or `"har_sym8"`, `steps_per_window` and
   `batch=8` from the cache variables.
2. Build the HAR model exactly as ODT's `train_c.c` / `train_c_sym.c` do
   (factory layer API, same topology, same SGD hyperparameters, weight
   quantization per `ODT_BENCH_SYM_BITS`), random init with a fixed seed.
3. `odtHookSet(onEvent, NULL)` where `onEvent` maps the six events to
   `rig_phase_begin/end`.
4. Forever: `rig_set_epoch(epoch, step)`; `rig_window_begin()`; for
   `steps_per_window` steps: 8 times `calculateGradsSequential` on the next
   sample (grads accumulate, as the macro-batch loader does today), then
   `scaleOptimizerGradients(computeMeanScaleCE(8, label))` (the loss uses
   `REDUCTION_MEAN`, ODT sums raw per-sample grads; without the scale the
   update is 8x too large, see `TrainingEpochDefault.c`), then
   `optimizerStep(optimizer)` from `Optimizer.h` (the only entry point that
   fires the optimizer hook; the raw vtable call fires nothing), then zero the
   grads; the scale and the zeroing sit outside the OPTIMIZER phase, so the
   occurrence counts below are unchanged; mean loss over the window;
   `rig_window_end(mean_loss)`; `sleep_ms(IDLE_MS)` with IDLE_MS 20 so the
   host sees a clean gap between windows.
   Samples cycle through the subset; `epoch` increments each time index
   wraps; `step` counts optimizer steps since boot.

Occurrence counts per window follow from this loop and are what the host
expects: forward and backward `steps × batch` times each (80 at the
defaults), optimizer `steps` times (10). Each forward or backward occurrence
is one sample, a few ms on the Pico 2, comfortably above the ~500 us floor.
The selftest firmware is the `batch = 1` case, where all three counts equal
`steps`.

The window loss must trend down over the first epochs; that is the sanity
check (§6), not a parity check against PyTorch. ODT's HAR example trains
with macro-batch 64 (lr 0.01, momentum 0.9, weight decay 0, seed 42); batch
8 with the same hyperparameters is a different regime, fine for the trend
check, not comparable to the example's curves.

Expected timing (to be measured, drives manifest values): a few ms per
sample forward+backward on the Pico 2, so a step of 8 is tens of ms and a
window of 10 steps a few hundred ms; `seconds_per_repeat = 3` holds several
windows. If a window exceeds ~1 s, lower `ODT_BENCH_STEPS_PER_WINDOW`.

### 5.4 Job bundle

```toml
[firmware]
elf       = "har_benchmark_float32.elf"
git_sha   = "<base project sha>"
config_id = "har_float32"          # must equal the firmware's spec config
[rig]
dut = "rp2350"
[measurement]
n_steps   = 10                     # = ODT_BENCH_STEPS_PER_WINDOW
repeats   = 10
timeout_s = 300
```

## 6. Rig side (odt-energy-rig)

### 6.1 Parser and run checks

- `rig/uart.py` `FirmwareSpec` gains optional `config: str | None` and
  `batch: int | None` from the spec line; `Win` gains optional
  `fwd_cyc, bwd_cyc, opt_cyc, epoch, step, loss` from `key=value` fields
  after the four positional ones. Unknown keys still ignored.
- `rig/run.py` `check_spec`: if the firmware reports `config` and it differs
  from `manifest.config_id`, `RunError("firmware config X but manifest
  config_id Y: wrong or stale .elf?")`. `meta.toml` gets `config`, `batch`,
  and `loss_first`/`loss_last` per repeat when present.

### 6.2 energy.csv schema 2

Columns: `schema, repeat, phase, n, t_us, e_uJ, i_uA, e_step_uJ, uart_dt_pct,
cyc`. `cyc` on phase rows is the median per-occurrence cycles from the UART:
`fwd_cyc / (steps × batch)` and `bwd_cyc / (steps × batch)` for forward and
backward, `opt_cyc / steps` for the optimizer; on the window row the median
window cycles; empty
when the firmware reports none (RP2040, selftest before this change). Old
schema-1 readers that select by column name keep working; `SCHEMA = 2`.
`read_energy_csv` accepts both. This pins #10 once the first HAR run
confirms nothing else is missing.

### 6.3 `rigctl check <job-id>`

`rig/check.py`, `check_job(rows, meta, wins) -> list[str]`, exit 0 on an
empty list, 1 otherwise, output in the `rigctl selftest` style:

- job state `done`
- `windows >= 3` in every repeat
- every marker in `meta.markers` except `window` has a phase row whose `n`
  matches the expected occurrences per window: `steps_per_window × batch`
  for forward and backward, `steps_per_window` for optim (`batch` from the
  spec line, 1 when absent)
- `|uart_dt_pct| <= 0.1`
- per phase with `cyc` present: `|cyc * 1000 / sys_clk_khz - t_us| <=
  max(0.5 % of t_us, 2 sample periods = 20 us)` (cycles at `sys_clk_khz` kHz
  give microseconds as `cyc * 1000 / sys_clk_khz`; the selftest today shows
  the two clocks within 0.006 %). The floor is needed because `t_us` comes
  from the PPK2 at 100 kHz and is therefore quantized to 10 us: on a 500 us
  phase 0.5 % is 2.5 us, a quarter of one sample, so the percentage alone
  would flag the sampling grid rather than the DUT.
- when `loss` present: the loss is judged across the job, not per repeat
  (changed 2026-09-08, rig issue #19): the mean window loss of the last
  repeat must be below that of the first repeat; with a single repeat its
  second half must be below its first. At one step per window the loss is an
  8-sample mean and rises as often as it falls between neighbouring windows,
  so a per-repeat last `<` first was a coin toss. Repeats with fewer than 3
  loss values are left out; no loss at all is a skip.
- window energy balance: `sum(phase e_uJ * n) <= e_window_uJ * 1.01`

`rigctl selftest` keeps its own stricter bands; `check` is the generic
verdict for any benchmark job.

### 6.4 Fake backend

`FakeBackend` emits the new `spec` and `win` fields (config from the
manifest, `batch` from a fake-mode knob so both the `batch = 1` and the
`batch = 8` occurrence structure are exercised, per-phase cycles consistent
with the synthetic phase durations at 150 MHz, a decreasing loss) so `test_e2e_fake` covers parser, schema 2 and
`rigctl check` without hardware.

## 7. Testing

| Tier | Where | What |
|------|-------|------|
| Unit | rig repo pytest | parser fields, `check_spec` config mismatch, schema 2 writer/reader, `check_job` on synthetic rows including each failure mode |
| Fake E2E | rig repo pytest | submit → rigd → rig-run (fake) → done/ → `rigctl check` exit 0 |
| Unit | ODT ctest | six hook events in order, none when unset |
| Host run | base project `HOST-Debug -DODT_EXAMPLE=har_benchmark` | runs, prints spec/win lines to stdout, loss decreases |
| Hardware | rig | `rigctl selftest` on the Pico 2 (rig-a at the time, rig-b since 2026-09-15) PASSED (library validated); `rigctl submit` HAR FLOAT32 bundle → `rigctl check` exit 0; same for SYM@8 |

The last row is the first end-to-end test. Its record goes to the rig
README (numbers) and closes #10 and #17; #419 closes on the ODT side.

## 8. Open points carried forward

- Bigger dataset / real epochs: seam in §5.2, `epoch`/`step` fields in §3.2.
  Sizing: 4.6 KB per FLOAT32 sample, ~800 samples fit the Pico 2 flash, the
  HAR training split has 7352.
- RP2040 contrast rig (#8): library ready, example needs `time_us_64` in
  place of DWT (already handled by `dwt_cyccnt=no`) and a `PICO1` bundle.
- Release mechanics: the base project pins a tag of odt-energy-rig; bumping
  it is a one-line change there.
- Accuracy per window (#20, v0.2.8): `rig_window_end_ex(loss, "acc=<hits>/<n>")`
  appends `key=value` fields after `loss=`; the host records `acc_first`/
  `acc_last` in `meta.toml`, `rigctl check` does not judge them. The base
  project counts argmax hits over the window's `steps x batch` samples.
