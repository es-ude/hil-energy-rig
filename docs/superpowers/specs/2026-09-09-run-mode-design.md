# Run mode for the energy rig — energy to solution

Status: draft for review (2026-09-09). Design brief from a second session,
its claims re-verified against the two HAR jobs of 2026-09-08 and the code
at v0.2.8 (§1.2). Scope: odt-energy-rig only; the benchmark firmware
(OnDeviceTraining-base-project) consumes the contract written here, it is
not changed here.

## 1. Goal and evidence

### 1.1 Goal

A second capture mode in which the DUT signals the start and the end of a
training run on a marker pin and the rig measures the whole run: joules from
the first training step to the firmware's stopping criterion, with the energy
of every step and every phase kept inside the run, plus the boot energy before
it. The result answers "how much energy did this configuration need to reach
its stopping criterion", which the periodic mode can only extrapolate.

The periodic mode ("windows") stays unchanged: `rigctl selftest`,
`firmware/rig_selftest.c` and every existing bundle depend on it, and energy
per step of a stationary workload is still its job.

### 1.2 Evidence from the first HAR runs (Pico 2, then rig-a, rig-b since 2026-09-15; 2026-09-08, rigd 0.2.3)

Jobs `20260908-124234-leo-264c` (float32) and `20260908-124554-leo-4c3f`
(sym8), 1 step per window, batch 8, 10 repeats of 10 s, firmware
OnDeviceTraining-base-project PR #2 at 3eb20f6a.

| | float32 | sym8 |
|---|---|---|
| window (= 1 step of 8 samples) | 1.123 s, 70.6 mJ | 2.251 s, 139.4 mJ |
| forward / backward per sample | 41.4 ms / 98.3 ms | 126.5 ms / 137.0 ms |
| optimizer per step | 1.83 ms | 140.8 ms |
| gap between windows (trace) | 26.6 ms | 26.8 ms |
| phases as share of window | 99.65 % | 99.88 % |
| unmarked time per window | 2.8 ms | 2.8 ms |
| current in every phase | 18.3-19.9 mA | 18.3-19.9 mA |

Both jobs pass `rigctl check` under 0.2.3 and 0.2.8. Cycles and marker
durations agree within the 10 us sampling grid (worst 0.17 % on the 1.83 ms
optimizer phase). The loss per step is the same in both configs on 38 of the
44 common steps (|delta| < 0.005, max 0.033), so at this stage sym8 costs 2x
per step for the same trajectory. The identity to five digits is surprising
for 8-bit weights and is a firmware-side question, not a rig one.

What the runs show about the periodic model:

- A repeat is a capture, not a training unit. 10 s covered ~1.1 epochs of the
  64-sample subset for float32 and ~0.55 for sym8, by coincidence.
- The float32 job lost its step 0 to the warm-up discard (its uart.csv starts
  at step 1); the trajectory's first point is missing by construction.
- Loss against cumulative energy, the figure that matters, is today
  reconstructed from E_step and the UART step counter. It is exact only while
  the cost per step is stationary, which is what the mode assumes and cannot
  test.
- The raw capture is held in RAM as Python lists during `Ppk2Rig.collect`
  (about 240 MB per minute before conversion, 30 MB as float32 + uint8), so a
  multi-minute capture needs streaming integration, not a bigger buffer.
- The one `exit(1)` in the benchmark firmware lands after `rig_init`; the rig
  then fails the D0 guard after one repeat length with a message blaming the
  logic-port VCC. Not a timeout, but a misleading diagnosis.

## 2. Scope

In scope: manifest field `mode`, the run-mode sequence in `rig-run`,
streaming capture and integration, the new `steps.csv`, energy.csv schema 3,
meta.toml fields, `rigctl check` for run mode, a run-mode selftest firmware
build and `rigctl selftest --run`, `rig_marker` API additions, the
INTERFACE-419.md contract, fake backend and tests.

Out of scope (§10): the benchmark firmware's own stopping criterion and its
`rig_run_*` calls (base project), a seed handshake over UART RX, a data
marker (D6), a fault pin (D7), plots, Slurm.

## 3. Concepts

### 3.1 Two modes

| | windows (today) | run (new) |
|---|---|---|
| unit of a repeat | fixed-length capture of `seconds_per_repeat` | one training run, power-on to the run's end |
| what ends a repeat | sample count | falling edge of the run marker (or `max_run_s`) |
| repeat = | another slice of the same forever-loop | power cycle, boot, run from scratch |
| statistic | median over windows, then over repeats | per step; medians over steps, then over repeats |
| D0 window | N identical steps (`n_steps`) | exactly 1 step |
| guard | D0 edge within one repeat | D4 rising edge within `RUN_START_S` |
| primary file | energy.csv | steps.csv (+ energy.csv) |

### 3.2 Marker classes

The spec line's `markers=` list is extended; the host classifies each marker
by its name, not by its channel number:

| class | names | meaning | attribution |
|---|---|---|---|
| envelope | `run` | high from the first training step to the stopping criterion | E_run |
| window | `window` | one training step (run mode) / N steps (windows mode) | E_step |
| phase | `forward`, `backward`, `optim`, future names | inside a window | per step and per occurrence |
| run-level phase | `eval` | inside the envelope, outside every window | E_eval, per occurrence |

A phase marker seen outside a window in run mode (or an `eval` interval
inside a window) is a contract violation reported by `rigctl check`, not
silently attributed. In windows mode the host ignores envelope and run-level
markers (they have no windows-mode meaning and must not produce the "no
occurrences" failure of today's `analyze_repeat`).

### 3.3 Energies of one repeat

With `t_on` the first sample above `DUT_ON_UA` (1000 uA) after the power
cycle, `t_run0`/`t_run1` the D4 edges:

    E_boot     = 3.3 V * integral I dt over [t_on, t_run0)      boot ROM, XIP, rig_init (incl. the 200 ms LED), model build
    E_run      = ... over [t_run0, t_run1)                        the figure: energy to solution
    E_train    = sum of E_window over D0 windows inside the envelope
    E_eval     = sum over eval intervals inside the envelope
    E_overhead = E_run - E_train - E_eval                        idle gaps, UART reporting, data wrap

E_step_i = E_window_i (steps_per_window is 1 in run mode, §4.3). The
cumulative training energy at step i, `e_cum_uJ`, is the sum of E_window over
windows 0..i; loss against `e_cum_uJ` is the trajectory. E_run per step
(`e_run / steps`) is what a benchmark that wants "all-in" numbers uses; both
are written.

## 4. Firmware contract (INTERFACE-419.md, new §6)

### 4.1 Markers

| Pico pin | GPIO | PPK2 | name | class |
|---|---|---|---|---|
| 9 | GP6 | D4 | run | envelope |
| 10 | GP7 | D5 | eval | run-level phase |

D0-D3 as today. The rules of INTERFACE-419.md §1 keep: one wire per state,
set before / clear after, no binary encoding across lines, shortest phase
about 500 us. Two additions:

5. **UART silence applies to D0 windows, not to the envelope.** `win` lines
   are sent inside the run, in the gap after each step, and that cost is part
   of E_run by design (it is overhead the firmware chose; ~10 ms at 115200
   baud for a full `win` line, ~1 % of a float32 step). Records that belong
   to the envelope itself are sent outside it: `run,begin` before D4 rises,
   `run,end` after D4 falls.
6. **After the run the DUT goes quiet.** All markers low, no UART, no
   peripheral switching, until power-off. The library provides `rig_halt()`.

### 4.2 Records

    spec,...,markers=D0:window|D1:forward|D2:backward|D3:optim|D4:run[|D5:eval]
    run,begin,step=<s>[,<extra>]                       before D4 rises
    win,<nr>,<steps>,<us>,<cyc>,...                    unchanged; one per step, after D0 falls
    eval,<nr>,<us>,<cyc>,step=<s>[,<extra>]             after D5 falls (extra: e.g. acc=<hits>/<n>)
    run,end,<steps>,<us>,<cyc>,reason=<done|fault|...>[,<extra>]   after D4 falls
    fault,<text>                                        any time; then halt

`run,end`'s positional fields mirror `win`: steps since `run,begin`, run
duration in the firmware's time base, run cycles. `reason=done` means the
stopping criterion was met; anything else is a failed run. `<extra>` on
`run,end` is where the firmware describes its criterion (`stop=steps:300`,
`stop=loss:0.5`); the host copies it into meta.toml and does not interpret it.
The firmware may also put `stop=` into `extra_spec` so it is known before the
run.

### 4.3 Rules for a run-mode firmware

1. `steps_per_window = 1`; `rig-run` refuses anything else in run mode (one
   meaning of "step" in every file, one `win` line per step).
2. Boot -> `rig_init` -> build model -> `rig_run_begin()` -> loop { step
   inside `rig_window_begin/end` } until the criterion -> `rig_run_end("done",
   extra)` -> `rig_halt()`. The criterion is the firmware's: fixed step count,
   loss threshold, accuracy on a held-out set (`rig_eval_*`), or anything
   else. The rig does not know it and does not need to.
3. Every failure path calls `rig_fault(text)` instead of `exit(1)`: it emits
   the `fault` record, lowers every marker (D4 included, which ends the
   capture) and halts. `rig-run` fails the job with `text` in the error.
4. Repeats are reruns of the same firmware from reset. With a fixed seed and
   no RNG or timing dependence in the data path the trajectory is identical
   across repeats, and the repeats measure the rig, not the training's
   variance (§9 decision 2). The rig records the per-repeat loss series and
   does not judge their equality; whether a firmware is deterministic is its
   own claim.

### 4.4 rig_marker API additions

```c
typedef struct { ...existing...,
    uint8_t pin_run, pin_eval;     /* GPIOs; defaults 6, 7 */
    uint8_t d_run, d_eval;         /* PPK2 channels; defaults 4, 5 */
    uint8_t run_mode;              /* 0 (default): spec line as today; 1: D4:run (D5:eval) listed, pins driven */
} rig_config_t;

void rig_run_begin(const char *extra);                   /* "run,begin,step=<s>[,extra]" then D4 high */
void rig_run_end(const char *reason, const char *extra); /* D4 low, then "run,end,..." */
void rig_eval_begin(void);                               /* D5 high */
void rig_eval_end(const char *extra);                    /* D5 low, then "eval,..." */
void rig_fault(const char *text);                        /* "fault,<text>", all markers low, halt */
void rig_halt(void);                                     /* all markers low, loop forever (pico: __wfi) */
```

`extra` follows the `rig_window_end_ex` rules (<= 80 bytes, no CR/LF, none
of the fixed keys). Host backend: markers no-ops, records to stdout,
`rig_halt` returns (so a host test can end). `run_mode = 0` keeps the spec
line byte-identical to today: no existing firmware changes behaviour.
`run_mode = 1` lists `D4:run` and, unless `d_eval` is `RIG_UNUSED` (0xFF),
`D5:eval`; a listed marker must be wired on the rig (`check_spec`), so a
firmware that does not evaluate on-device sets `RIG_UNUSED` and runs on a rig
with D4 alone.

### 4.5 rig_selftest in run mode

`-DRIG_SELFTEST_RUN_STEPS=N` (default 0 = forever, windows mode): the
selftest sets `run_mode = 1` and `steps_per_window = 1`, calls
`rig_run_begin`, produces N windows of one reference step each (forward
2000 us, backward 2500 us, optimizer 500 us, then `IDLE_MS`), then
`rig_run_end("done", "stop=steps:N")` and `rig_halt`. The per-step reference
values are therefore the windows-mode ones unchanged (phase times, one
occurrence of each phase per step, the registry's `selftest_e_step_uJ` band);
a step with its gap takes ~65 ms, so N = 100 runs ~7 s and N = 9000 ~10 min.
Built as `rig_selftest-run-<dut>.elf` next to the existing one;
`deploy/install.sh` copies both. This is the hardware sentinel for run mode
and the long-capture validation (§8.3).

## 5. Manifest and registry

```toml
[measurement]
mode      = "run"          # default "windows"
max_run_s = 900            # run mode only: D4 must fall within this; <= MAX_RUN_S (3600)
repeats   = 3              # power cycles
timeout_s = 3000           # >= repeats * (max_run_s + RUN_OVERHEAD_S) + FLASH_OVERHEAD_S, else refused
# n_steps: optional in run mode; if given it must be 1
# seconds_per_repeat: refused in run mode
```

`RUN_OVERHEAD_S = 45` (power cycle, `WARMUP_S`, `RUN_START_S`, tail),
`FLASH_OVERHEAD_S = 60`. `MAX_TIMEOUT_S` stays 4 h, which bounds
`repeats * max_run_s` at about 3.9 h per job. In windows mode `max_run_s` is
refused and everything is as today.

Registry: `logic_map` already carries `d4 = "GP6"` and `d5 = "GP7"` on every
rig; `check_spec` refuses a firmware marker without a wired channel, so a
run-mode firmware on an unwired rig would fail at the banner, not at the guard.
Since the 2026-09-15 rebuild all four rigs (rig-a..rig-d) have GP2..GP9 on
D0..D7 at `wiring` 1; WIRING.md §4 lists the full map, no rewiring is needed
for run mode.

## 6. rig-run in run mode

### 6.1 Sequence

1-4 as today: preflight, power on, settle, flash, banner, `check_spec`
(plus: `steps_per_window == 1`, `run` marker present, `max_run_s` set).
Then per repeat:

5. `meter.power_off()` (after the flash the DUT is running a run nobody
   measures; the power cycle discards it); `meter.start()`; discard
   `WARMUP_S` (1.0 s: the meter's warm-up doubles as the off time in which the
   3V3 rail discharges); `uart.drain()`; `uart.start()`; `meter.power_on()`.
6. Stream chunks of `CHUNK_S` (0.5 s) through the integrator (§6.2) and the
   trace writer (§6.3) until the integrator reports the D4 falling edge, or
   `RUN_START_S` (30 s) passes without a D4 rising edge, or `max_run_s`
   passes after the rising edge.
7. `uart.read_for(TAIL_S)` for the `run,end` record; `uart.stop()`;
   `meter.stop()`; `meter.power_off()`.
8. Parse the repeat's UART: the `boot`/`spec` pair must be present (proof of
   the reset) and equal to the banner's; `win` lines; `eval` lines; the
   `run,end` record; any `fault`.

Failures: no D4 rise within `RUN_START_S` -> `RunError("D4 shows no rising
edge within 30 s: firmware never started a run, or D4 not wired (logic_map),
or logic-port VCC missing")`. `max_run_s` exceeded -> write everything
captured so far (steps.csv, energy.csv, meta with `run_end = "max_run_s"`),
then `RunError`. `fault` record -> same, `RunError("firmware fault: <text>")`.
No `run,end` record after a D4 fall -> `RunError`. A run with fewer than
`MIN_STEPS` (3) steps is written and left to `rigctl check`.

### 6.2 Streaming integration

`Meter` gains `stream(chunk_s) -> Iterator[(cur, bits)]`: gapless consecutive
chunks. Unlike `collect`, nothing is truncated: samples the device delivers
beyond a chunk's target carry into the next chunk, every sample is yielded
exactly once, and each chunk is converted to numpy on arrival (no Python
lists across chunks). `collect` stays for windows mode.

`RunIntegrator` (new module `rig/runmode.py`) consumes chunks and holds only
open state: the previous sample's bits, the per-marker rising-edge index and
running sums (samples, sum of current) of every open interval, the DUT-on
detection, boot sums, the envelope sums, and the closed records. It emits:

- a `StepRecord` when D0 falls: window nr, start index, samples, energy,
  mean current, per-phase occurrence list (samples, energy each);
- an `EvalRecord` when D5 falls outside a window;
- the `RunRecord` when D4 falls: envelope start/end, E_run, E_boot, steps,
  evals.

`finalize()` closes the stream at the last sample when the capture ends
without a D4 fall (`max_run_s`, `RUN_START_S`): an open envelope becomes a
`RunRecord` ending at the last sample with `run_end = "max_run_s"`; an open
window (and the phases open inside it) is not a step: it is dropped from
steps.csv, its energy stays in E_run and hence in E_overhead, and meta.toml
records `open_window = true` for the repeat. Without a D4 rise there is no
run row; E_boot runs to the last sample. A `fault` lowers D4, so it takes the
normal path.

Invariants, each a unit test: every sample is counted in exactly one of
{before on, boot, envelope, after}; an edge on a chunk boundary is seen
(the previous sample's bits are the context, as `phase_intervals` does with
one sample of context today); cutting a synthetic run at every chunk offset
gives byte-identical records; a phase open at a window's fall is closed at the
window's fall (same clipping rule as today); `finalize()` with D4 and D0 high
yields a run row, no step for the open window, and every sample accounted
for. Memory stays O(records), not
O(samples): a 40-minute run at 100 kS/s is ~2400 step records.

Per-step cross-check: `uart_dt_pct` per step (marker duration against the
`win` line's `us`), and for the run the envelope duration against
`run,end`'s `us`. A lost USB block inside a step shows as a short step
against its UART duration; one at a step boundary loses an edge and shows as
a step-count mismatch (§7.4). Sample yield against wall clock is logged
per repeat as information.

### 6.3 Raw trace

Chunks are appended to a float32/uint8 buffer and flushed every
`TRACE_FILE_S` (60 s, ~30 MB RAM, ~5 MB on disk) to
`trace_<rep>_<k>.npz` (`k` from 0; the last file is shorter). The existing
retention glob `results/trace_*.npz` matches, so `trace_retention_days`
applies unchanged. No decimated overview file: steps.csv is the durable,
plottable record; raw chunks are evidence within the retention window.

## 7. Results

### 7.1 steps.csv (new, schema 1)

One row per (repeat, window, phase), long format like energy.csv:

    schema,repeat,window,step,phase,n,t0_us,t_us,e_uJ,i_uA,cyc,uart_dt_pct,epoch,loss,acc,e_cum_uJ

- `phase = window`: `n = 1`, `t0_us` window start relative to the D4 rise,
  `t_us`/`e_uJ`/`i_uA` of the window, `cyc` from the `win` line,
  `uart_dt_pct` of this window, `epoch`/`loss`/`acc`/`step` from the `win`
  line, `e_cum_uJ` cumulative E_train through this window.
- phase rows (`forward`, `backward`, `optim`, ...): per-window **totals**:
  `n` occurrences, `t_us` and `e_uJ` summed, `i_uA` = e/t, `cyc` the `win`
  line's per-phase sum; columns not named are empty.
- `phase = eval`: `window` empty, `step` from the `eval` record, `t0_us`,
  `t_us`, `e_uJ`, `cyc`, `acc` from the record's extra.

Windows and `win` lines are paired in order; a count mismatch leaves the
unpaired side with empty UART columns and is a `rigctl check` failure.

### 7.2 energy.csv schema 3

Columns unchanged (`schema,repeat,phase,n,t_us,e_uJ,i_uA,e_step_uJ,
uart_dt_pct,cyc`); `SCHEMA = 3` marks that rows may carry envelope names and
that in run mode the `window` row is per step. In run mode a repeat has:

- `window`: `n` = steps, medians per step; `e_step_uJ = e_uJ`; a run with
  no step writes `n = 0` and empty measurements, so the file stays readable
  and `rigctl check` (§7.4 rule 2) rejects it.
- phase rows: medians per occurrence over the whole run (as today's per
  window), `n` = median occurrences per step.
- `run`: `n = 1`, envelope duration and energy, `e_step_uJ = e_run / steps`
  (empty when `steps = 0`), `uart_dt_pct` envelope vs `run,end`, `cyc` from
  `run,end`.
- `boot`: `n = 1`, duration, energy, mean current; `e_step_uJ`,
  `uart_dt_pct`, `cyc` empty.
- `eval` when present: `n` = count, medians per occurrence.
- `agg` rows: medians over repeats, as today.

Windows mode writes schema 3 with the same rows as schema 2.

### 7.3 meta.toml

`mode`, `max_run_s`, per repeat (lists as `loss_first` today): `run_steps`,
`run_t_us`, `run_e_uJ`, `boot_e_uJ`, `run_end` (`done`, `fault`, `max_run_s`
or the firmware's reason), `run_extra` (the `run,end` extra verbatim),
`rebooted` (banner seen after the power cycle), `open_window` (a window was
still open when the capture ended, §6.2). `loss_first`/`loss_last`,
`acc_first`/`acc_last` as today. uart.csv keeps every line; the boot lines
after each power cycle fall under that repeat's number.

### 7.4 rigctl check in run mode (`meta.mode == "run"`)

Per repeat, output in the existing style, exit 1 on any problem:

1. exactly one `run` row, `run_end == "done"`, `rebooted == true`
2. `steps >= MIN_STEPS` (3, the existing `MIN_WINDOWS`)
3. windows in the trace == `win` lines == `run,end`'s step count
4. occurrence counts per phase exact in **every** window (`steps_per_window
   x batch`, i.e. `batch` for forward/backward, 1 for optim); report the first
   offending window and how many
5. `|uart_dt_pct| <= 0.1` for every window and for the run row
6. cycles vs marker per phase on the repeat's median rows, as today
7. energy balance per window (phases <= window x 1.01, worst reported) and
   per run (`E_train + E_eval <= E_run x 1.01`); the overhead share is
   printed as information
8. loss trend per run: mean of the last quarter of the windows below the mean
   of the first quarter (skipped below 12 windows or without loss)
9. no phase interval outside a window, no eval interval inside one

The windows-mode checks stay as they are.

## 8. Testing

### 8.1 Unit

`RunIntegrator` against synthetic runs built by `rig/synth.py` (a new
`build_run(steps, ...)`: boot ramp, D4 envelope, N windows with the existing
step structure, optional eval intervals, halt tail), with exactly known
energies; each invariant of §6.2, including the chunk-offset sweep and one
deliberately broken integration as mutation check. steps.csv writer/reader,
schema 3 writer/reader, `check_job` run-mode failures one by one, manifest
validation of the new fields, spec-line parsing with `D4:run|D5:eval`,
`rig_marker` host backend: the new records (`tests/test_rig_marker_host.py`).

### 8.2 Fake end-to-end

`FakeBackend` in run mode (`RIG_FAKE_MODE`: `run-ok`, `run-no-d4`,
`run-overrun`, `run-fault`): synthesises the power-cycle banner, the run,
`win`/`run,end`/`fault` lines consistent with the trace; `FakeMeter.stream`
delivers it in chunks. `test_e2e_fake`: submit -> rigd -> done -> `rigctl
check` exit 0 in run mode; overrun and fault end in `failed/` with the right
error.txt; windows-mode tests unchanged.

### 8.3 Hardware

1. `rigctl selftest --run rig-b` with `rig_selftest-run-rp2350.elf`
   (`RIG_SELFTEST_RUN_STEPS` = 100): checks step count == N, phase times
   2000/2500/500 us, one occurrence each per step, E_step within the
   registry band, run `uart_dt_pct`, `rebooted`. This validates the power
   cycle as reset, D4 wiring, and toggling the output while the PPK2 samples.
2. Same with N = 9000 (~10 min): the long-capture validation the brief asked
   for. Pass = check PASSED and sample yield >= 99.9 %.
3. HAR run bundle from the base project once it implements §4.3: with a fixed
   step count the acceptance criterion is `E_train / steps` within 1 % of the
   windows-mode E_step of 2026-09-08 (70.6 mJ float32, 139.4 mJ sym8); the
   loss series is expected to match the windows-mode uart.csv step for step
   (same seed, same data order) and a difference is a firmware finding.

## 9. Decisions (the brief's six points)

1. **Stopping criterion: the firmware's, not the rig's.** The rig measures
   from D4 rise to D4 fall and records the firmware's `reason=` and `stop=`
   text. Fixed step count, loss threshold and on-device accuracy are all
   benchmark properties like batch and learning rate; encoding one of them in
   the manifest would make the rig judge training. For the current HAR
   firmware a fixed step count adds little beyond a measured (not
   extrapolated) trajectory, step 0 and the boot energy, and it is exactly
   the acceptance test of §8.3.3; the mode earns its keep once a firmware has
   a state-dependent cost. Rejected: `stop_steps` in the manifest (the rig
   cannot enforce it anyway), a compile-time knob only (invisible to the
   results; `stop=` in the records fixes that).
2. **Capture from power-on; repeat = power cycle.** The meter runs before the
   DUT is powered, so E_boot is measured and every repeat is a true reset
   proven by the banner. Timeout: new `max_run_s` for the run, existing
   `timeout_s` as the daemon's watchdog with a validated relation. No seed
   over UART RX: rig_marker has no RX path, the benchmark would need a
   handshake, and identical-seed repeats are what validates the measurement
   (E_run repeatability, identical loss series). Seed variation is a
   benchmark design question, answered with separate bundles; a `start`
   record over RX is the documented extension (§10). Rejected: capture from
   the D4 rise only (loses boot; the D4 guard would still need the power-on
   reference), openocd reset instead of a power cycle (a probe session per
   repeat, no boot energy).
3. **Streaming integration; raw trace in 60 s files; no decimated file.**
   Cross-checks for lost samples: per-step and per-run `uart_dt_pct`,
   window count against `win` lines and the firmware's step count, sample
   yield logged. Rejected: per-step integration only without raw files (no
   evidence for a disputed step), an overview trace kept forever (steps.csv
   already is the durable curve).
4. **steps.csv as the primary file, energy.csv schema 3 with `run`/`boot`/
   `eval` rows so existing consumers keep working.** Check criteria §7.4.
   Plots stay out of the rig (0.2.7).
5. **`mode = "windows" | "run"`** with the field sets of §5; `logic_map` d4/d5;
   wiring 2; `check_spec` validates the marker classes.
6. **rig_marker API of §4.4**; the benchmark loop contract of §4.3 goes into
   INTERFACE-419.md. Not added: D6 `data` (2.8 ms per step, 0.15-0.3 %, is
   inside the window and thus already in E_step; a pin can be added under the
   phase class without host changes if attribution is ever wanted), D7
   `fault` (a UART record names the cause, a pin cannot).

## 10. Open points and extensions

- Seed over UART RX: `start,seed=<n>` from the rig after the power cycle,
  `rig_run_wait_start()` in the firmware; would also allow a rig-controlled
  run start without a power cycle. Needs RX in `rig_hw_pico.c` and a manifest
  `seeds` list. Not before a benchmark asks for it.
- RP2040 run mode works as far as the library goes (`cyc` empty); the run
  selftest for the Pico 1 waits for #8.
- `MAX_TIMEOUT_S` (4 h) bounds a job; a multi-hour campaign is several jobs.
- The 200 ms LED blink in `rig_init` sits inside E_boot. Constant, documented;
  removing it changes the selftest's boot reference and is a separate change.
- Hardware assumptions to confirm in §8.3.1: the 3V3 rail drops below the
  RP2350's POR threshold within `WARMUP_S`; the PPK2 accepts `toggle_DUT_power`
  while measuring (the nRF Connect app does this; ppk2-api untested here).

## 11. Rollout

1. Contract: INTERFACE-419.md §6, WIRING.md §4, `rig_marker` additions +
   host tests, `rig_selftest` run build. Tag v0.3.0 so the base project can
   pin it.
2. Host: manifest/registry, `stream`, `RunIntegrator`, results, check,
   selftest, fake backend, tests.
3. rig-b (Pico 2): D4/D5 are wired since 2026-09-15, `rigctl selftest --run` (§8.3.1, .2).
4. Base project: PR implementing §4.3 (fixed step count first), HAR run
   bundles, §8.3.3; README numbers.
