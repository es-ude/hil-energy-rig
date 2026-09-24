# Neutral measurement core, analysis profiles, eight equal channels

Status: sections 1-2 approved by Leo 2026-09-24; sections 3-4 decided by
Claude on Leo's "go with best effort" (same day).

## 1. Problem

The rig wants to offer all eight PPK2 logic channels (D0..D7, wired to
GP2..GP9 on all four rigs since 2026-09-15). Today only four are usable, and
they are not equal: the host attaches fixed meaning to marker *names*
(`window` gates the integration and is mandatory, `forward`/`backward`/`optim`
have fixed occurrence counts and `*_cyc` keys), a fifth channel has no role,
and the firmware drives each marker through its own `pin_*` field.

The cause is structural. The repository mixes a general measurement service
(queue, hardware access, capture) with one experiment (energy per training
step, es-ude/OnDeviceTraining#419). `run.py` interleaves capture and
training analysis in one loop, so every new use (run mode, eval, more
channels) lands in the service code.

Out of scope (Leo, 2026-09-24): moving to Slurm, moving the firmware to
another repo, the run-mode spec (2026-09-09; it gets rebased on this
architecture later, §8).

## 2. Architecture

```
rig-run
 ├─ core (neutral; channel names are labels only)
 │   preflight → power → flash → banner → start trigger → N x capture → power off
 │   writes: trace_<rep>.npz  uart.csv  channels.csv (NEW)  meta.toml (generic part)
 └─ profile (chosen per job; runs AFTER the capture on the stored data)
     train_steps (= today's analysis) → energy.csv, loss/acc/markers in meta.toml
     none                             → nothing extra
```

Capture and analysis are separated in time. The core writes every repeat
to disk as soon as it is captured (`trace_<rep>.npz`, as today) and keeps
only that repeat's `channels.csv` rows in memory; after the last repeat it
powers the DUT off and hands the profile a `Capture` that loads repeats one
at a time from `results/`. Memory stays at one repeat (a 60 s repeat, the
manifest maximum, is 6 M samples, about 54 MB as float64 + uint8) no matter
how many repeats a job has (up to 1000). The profile therefore runs through
the same path on a live job and on a finished one (`rig-analyze`, §4.5).

## 3. Core

### 3.1 Banner

`parse_banner` returns a neutral `FirmwareSpec`:

| field | from | notes |
|---|---|---|
| `name`, `chip`, `sys_clk_khz`, `dwt_cyccnt` | boot line | unchanged |
| `config` | spec `config=` | unchanged, optional |
| `channels: dict[int, str]` | spec `chan=D<n>:<name>\|...` | NEW; `markers=` is read as an alias (old elfs); both present → `chan=` wins |
| `fields: dict[str, str]` | every other spec key=value | profiles read their keys from here (`steps_per_window`, `batch`, `*_us`, `idle_ms`, ...) |

The core requires only the boot line and a spec line after it. It no longer
requires a `window` channel or `steps_per_window`; those move to
`train_steps.validate`. Channel numbers outside 0..7, duplicate numbers or
duplicate names are a `SpecError`.

### 3.2 Checks before the capture (`check_spec`, core part)

Unchanged: chip vs registry, sys_clk vs expected, `config` vs manifest
`config_id`, and every named channel must be wired (`logic_map` has `d<n>`).
Moved to `train_steps.validate`: `steps_per_window == n_steps`, `batch >= 1`.

### 3.3 Start trigger

Today the core waits for an edge on `window` before the first repeat (#18
guard). Generic rule: the profile's `trigger(spec)` names the channel; if it
returns `None`, the lowest named channel is used; with no named channel at
all (a pure power capture) the core discards one warm-up slice and starts
without an edge guard -- there is nothing a missing logic VCC could corrupt.
(Changed after the plan review 2026-09-24; the first draft waited for an
edge on any channel, which would refuse exactly those jobs.) The timeout and error text
stay as today (up to one repeat, "check logic-port VCC ...").

### 3.4 `channels.csv` (new, always written)

One row per (repeat, channel) for D0..D7, all eight always, plus per repeat
one `total` row; then the same rows with `repeat=agg` as the median over
repeats (counts `edges`/`n_high` as `int(median)`, like `analysis.aggregate`
today; empty cells are left out of the median, all empty → empty). Columns:

| column | meaning |
|---|---|
| `schema` | 1 |
| `repeat` | repeat index or `agg` |
| `ch` | `D0`..`D7`, or `total` |
| `name` | label from the spec line, empty if unnamed |
| `edges` | rising + falling edges in the capture |
| `n_high` | complete high intervals (rise and fall inside the capture) |
| `t_high_us` | median length of the complete high intervals |
| `t_high_total_us` | sum of complete high intervals |
| `e_high_uJ` | median energy over one complete high interval |
| `e_high_total_uJ` | sum of energy over complete high intervals |
| `i_high_uA` | mean current while high (complete intervals) |
| `duty_pct` | share of samples at 1 (all samples, incl. clipped intervals) |
| `t_first_rise_us` | time of the first rising edge from capture start, empty if none |

The `total` row fills `e_high_total_uJ` with the energy of the whole capture,
`i_high_uA` with its mean current, `t_high_total_us` with its duration, the
rest empty. Empty cell = not defined (no complete interval). Numbers are
medians/sums exactly as `analysis.py` computes them today (same `energy_uJ`,
same edge detection), so the `train_steps` numbers for a named channel and
the channel row agree for an ungated channel.

### 3.5 `meta.toml`, generic part

As today, plus `profile = "<name>"` and `channels = { D0 = "window", ... }`
(named channels only). `markers`, `steps_per_window`, `batch`, `loss_*`,
`acc_*` are written by `train_steps` (so existing readers see them unchanged
for train_steps jobs).

## 4. Profiles

### 4.1 Interface

`rig/profiles/<name>.py`, registered in a fixed dict `rig.profiles.PROFILES`:

```python
NAME: str
def validate(spec: FirmwareSpec, manifest: Manifest) -> None     # raise RunError to refuse the job
def trigger(spec: FirmwareSpec) -> int | None
def analyze(cap: Capture, res_dir: Path, meta: dict) -> list[str] # writes its files, extends meta, returns warnings
def check(res_dir: Path, meta: dict) -> list[str]                # rigctl check: problems
```

`Capture` holds `spec`, `manifest`, `n_repeats` and `res_dir`; its
`repeats()` is a generator yielding `Repeat(index, current_uA, bits,
uart_lines)` loaded from `trace_<i>.npz` and `uart.csv` one at a time
(memory bound, §2). The core builds it after the capture; `rig-analyze`
builds it from a finished job (spec from the banner lines in `uart.csv`).
Profiles keep per-repeat results only (as `RepeatResult` does today), never
the samples.

An `AnalysisError` from `analyze` fails the job as today (rc 1, error.txt);
the core files (`trace_*`, `uart.csv`, `channels.csv`, generic `meta.toml`)
are written before the profile runs and stay.

### 4.2 Selection

Manifest `[measurement] profile = "train_steps" | "none"`, default
`train_steps`. Unknown name → `ManifestError` at submit. `n_steps` becomes
optional in the manifest parser; `train_steps.validate` requires it.

### 4.3 `train_steps`

Moves, unchanged in behaviour: `analysis.py` (window/phase integration),
the `win` line parsing with loss/acc/`*_cyc` and `expected_occurrences`
(from `uart.py`), `energy.csv` writing (`results.py`), `check.py`, the
uart-dt warnings. `validate`: `window` channel named, `steps_per_window` and
`n_steps` equal, `batch >= 1`. `trigger`: the `window` channel.
`energy.csv` stays schema 2 (same columns and rows). Values come from the
stored float32 traces instead of in-memory float64, so they can differ from
today's in the 7th significant digit; the tests compare with rel 1e-6.

### 4.4 `none`

`validate`/`analyze` do nothing; `trigger` returns `None`; `check` reports a
problem only when `channels.csv` is missing or has no repeat rows.

### 4.5 `rig-analyze <job-dir>`

New entry point: rebuilds the `Capture` from `results/` and re-runs the
profile named in `meta.toml` (or `--profile`). Refuses when traces are gone
(retention). Not used by `rigd`.

### 4.6 `rigctl check`

Dispatches on `meta.toml` `profile`; missing (jobs before this change) →
`train_steps`.

## 5. Firmware: `rig_marker` with one channel path

### 5.1 Channel layer

```c
typedef struct { ...
    uint8_t     pin_d0;               /* GPIO of D0; Dn is pin_d0 + n. Default 2. */
    const char *chan_names[8];        /* extra channels, NULL = unnamed */
    uint8_t     d_window, d_forward, d_backward, d_optim;   /* unchanged */
    ...
} rig_config_t;

void rig_chan_set(uint8_t ch, int level);           /* one channel */
void rig_chan_put(uint8_t mask, uint8_t value);     /* several channels, ONE register write */
```

- The per-marker `pin_window`/`pin_forward`/`pin_backward`/`pin_optim` fields
  are **removed**. A caller that set them gets a compile error instead of a
  silently different pin. The pin of every channel is `pin_d0 + n`; this is
  the rig wiring (WIRING.md §4) and makes the four markers and the extra
  channels identical.
- `rig_hw` loses `rig_hw_gpio(pin, level)` and gains
  `rig_hw_chan_init(pin_d0)` (all eight pins output, low) and
  `rig_hw_chan_put(mask, value)` (`gpio_put_masked(mask << pin_d0, value <<
  pin_d0)`). Window, phases and user channels all go through it.
- `rig_init` always claims all eight pins `pin_d0..pin_d0+7` as outputs, low.
  Documented: these GPIOs belong to the rig.
- Not ISR- or multicore-safe (read-modify-write of GPIO_OUT on RP2040):
  documented, as the markers already are only called from the main loop.

### 5.2 Spec line

`markers=` becomes `chan=` and lists the four markers plus every non-NULL
`chan_names[n]`: `chan=D0:window|D1:forward|D2:backward|D3:optim|D4:sync`.
`rig_init` emits `err,chan,<reason>` instead of the spec line when a channel
number is > 7, two names share a channel, or a name does not match
`[A-Za-z][A-Za-z0-9_-]{0,15}`; the host then fails with "no spec line" and
`uart.csv` shows why. The host enforces the same name pattern in
`parse_banner` (SpecError), independently of the firmware: names end up in
CSV files, and a leading `=`/`+`/`-`/`@` would be a spreadsheet formula.

### 5.3 INTERFACE-419.md

§1 describes eight channels and the `chan=` line; rule 1 ("one line per
phase") stays, but its reason changes: the firmware *can* now switch several
channels in one write (`rig_chan_put`); one line per phase stays because the
host's statistics are per channel.

## 6. Selftest: all eight wires in one run

### 6.1 Firmware

D0..D3 keep exactly today's structure (window of 10 steps, 2000/2500/500 us
phases, 50 ms idle), so the E_step bands of rig-a..rig-d stay valid. In the
idle time after `rig_window_end`, D4..D7 (named `s4`..`s7`) produce one
signature per frame:

```
rig_window_end(NAN);
sleep_ms(5);
rig_chan_put(0xF0, 0xF0);            /* D4..D7 rise together, one write */
sleep_ms(1); rig_chan_set(4, 0);     /* D4: 1 ms */
sleep_ms(1); rig_chan_set(5, 0);     /* D5: 2 ms */
sleep_ms(1); rig_chan_set(6, 0);     /* D6: 3 ms */
sleep_ms(1); rig_chan_set(7, 0);     /* D7: 4 ms */
sleep_ms(IDLE_MS - 9);
```

Every channel has a unique signature (D0 50 ms once, D1/D2/D3 2000/2500/500
us ten times, D4..D7 1/2/3/4 ms once), so any swapped or dead wire fails.
The pulses lie outside the D0 window and do not enter E_step.
`RIG_SELFTEST_HI`, the `-hi` elfs and `rigctl selftest --hi` are removed.

### 6.2 Host check (`check_selftest`)

Existing `energy.csv` checks unchanged (phase times ±1 %, 10 intervals per
window, E_step spread and band). New, from `channels.csv` per repeat:

- Frames per repeat F = D0's `n_high`. Expected pulses per frame c: D0 1,
  D1..D3 10 (steps per window), D4..D7 1. Each channel's `n_high` must lie
  in [(F-1)·c, (F+1)·c] (the capture boundary may clip one frame), and F ≥ 3.
- D4..D7 median `t_high_us` = 1000/2000/3000/4000 us within max(1 %, 20 us).
- D4..D7 `t_first_rise_us` equal within one sample (10 us): the single
  `rig_chan_put` is visible as a common edge.

The E_step bands are re-verified on all four rigs after the change (the
extra pins switch outside the window; expected shift < 0.1 %).

## 7. Compatibility and release

- Old elfs (`markers=`, no `chan=`) run unchanged under `train_steps`.
- Old bundles (no `profile`) default to `train_steps`; `energy.csv` schema 2
  and `rigctl check` output unchanged.
- Old finished jobs: `rigctl check` defaults to `train_steps`; `rig-analyze`
  works while their traces exist (no `channels.csv` needed as input).
- Firmware callers that set `pin_*` fields fail to compile (intended, §5.1).
- Fake backend and `synth` produce the D4..D7 signature so the e2e tests
  cover the selftest check without hardware.
- Release v0.3.0. After `sudo rig-install`: `rigctl selftest` on rig-a..rig-d.

## 8. Follow-ups (not in this change)

- Run-mode spec (2026-09-09): rebase onto this core — power cycle per repeat
  and end-of-run trigger are capture modes of the core; D4/D5 semantics a
  `train_run` profile.
- Merge base-project PR #2 with the new `rig_marker` (no `pin_*`).
