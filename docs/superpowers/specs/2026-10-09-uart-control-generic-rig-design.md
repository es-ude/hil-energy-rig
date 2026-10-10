# UART-controlled measurement and a generic signal rig

Date: 2026-10-09 · Branch `feat/uart-control-generic-rig` · Target version 0.5.0 (breaking)

Supersedes for this repo: the repeat/profile model of `docs/DESIGN.md` §4–§6 and the
training records of the interface document (`INTERFACE.md`, rewritten, §11). Revised after
an adversarial review of the first draft (41 agents, findings integrated; §13).

## 1. Purpose

Two changes in one release, because they rewrite the same code paths (`rig/run.py`,
firmware API, result formats, selftest):

1. **The DUT controls the measurement over UART.** Submit → rigd reserves a free matching
   rig → flash → the firmware boots and requests the start → the rig measures → the firmware
   requests the end, or the measurement ends at the requested maximum duration → results
   saved, rig released.
2. **A fully generic energy/latency rig.** No training model, no roles, no profiles. Eight
   equal signals named `signal 0` … `signal 7` everywhere a human reads them. No reference to
   the previous project name or the training project in versioned files or file names, except
   the allowlist of §11.4.

**Success criteria**

- A job without any training parameter runs end-to-end on the fake backend through rigd,
  for both end paths (`end` request, `max_duration_s`), and the rig is free and unpowered
  afterwards.
- A missing start fails the job within `timeout_s` (+ small bounded overhead) and frees the rig;
  uart.csv is kept.
- Ordinary UART output, including lines that *contain* the control words, never triggers.
  Output of the image that was on the DUT *before* flashing never triggers either.
- A start that arrives in the same read as the banner, or while blocking steps run, is never
  lost; cuts land on the mapped sample even though the PPK2 delivers in blocks.
- `results/meta.toml` states measurement start, end, duration, end reason and every control
  event; the selftest measures and checks the UART-cut accuracy on hardware.
- Hardware errors, meter stalls, cancel and watchdog kills leave the DUT unpowered, the
  UART/PPK2 ports closed, a readable partial trace and the rig free.

**Non-goals:** a host→DUT command channel; a sample-exact cut without a firmware-driven
edge (the user may drive any signal as their own sync edge); several spans per job; reading
results or bundles of earlier versions; renaming the GitHub repository.

## 2. Decisions taken with the user (2026-10-09)

| Topic | Decision |
|---|---|
| Upper bound | `max_duration_s` mandatory, counted from the actual measurement start, ≤ 4 h |
| `timeout_s` | mandatory; deadline **from rig-run start until the measurement starts** (power, flash, boot, waiting for start). Exceeded → job fails |
| Repeats | removed: one job = one measurement span, no `repeats`, no `seconds_per_repeat` |
| Selftest spread | across several single-span jobs: `rigctl selftest --runs N` |
| Start modes | manifest switch `start = "uart"` (default) or `"boot"` (startup is measured too) |
| Boot mode start | flash → power off → power on; measurement starts at power-on (cold boot) |
| Control words | `start` and `end` (not "stop") |
| Event strictness | duplicate `start` ignored + recorded; `end` before `start` fails the job; §4.3 |
| Sync | UART receive time only, accuracy documented and measured; no reserved sync signal |
| Name | distribution `hil-energy-rig`; Python package `rig` and CLI names unchanged |
| Paths | new paths, `install.sh` migrates the old ones once (§11.3) |
| Legacy | old bundles rejected with a hint; old results are not re-analysable (clear message) |
| Signal names | fixed `signal 0`…`signal 7`, assigned by the host, never sent by the firmware |

## 3. Manifest

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "…"
config_id = "my_benchmark"          # echoed by the firmware's spec line

[rig]
dut = "rp2350"
# rig_id = "rig-b"

[measurement]
max_duration_s = 120     # mandatory, number in [1e-5, 14400]; upper bound from measurement start
timeout_s      = 60      # mandatory, int in (0, 3600]; rig-run start -> measurement start
# start        = "uart"  # optional: "uart" (default) | "boot"
```

- Keys of the previous format are **rejected** with a message naming the replacement:
  `repeats` / `seconds_per_repeat` → "one span per job; set max_duration_s",
  `profile` / `n_steps` → "analysis profiles were removed; the rig is generic".
  Any other unknown key in `[measurement]` is rejected (a typo must not silently become a
  default).
- The span holds at most `floor(max_duration_s · 100 000)` samples (computed after rounding
  the product to 6 decimals, so float error cannot cost a sample): it never exceeds
  `max_duration_s`. A value below one sample period (`1e-5` s) is rejected (amended
  2026-10-10, finishing-gate review).

## 4. UART control protocol and firmware API

### 4.1 Records (INTERFACE.md §3)

```
boot,<name>,chip=<rp2040|rp2350>,sys_clk_khz=<n>,dwt_cyccnt=<yes|no>[,<extra>]
spec,config=<id>,signals=<n>|<n>|...[,<extra>]
err,signals,<pin_d0|long>                   instead of spec when the config is invalid
!rig,start                                   request measurement start
!rig,end                                     request measurement end
```

- `err` reasons: `pin_d0` (outside 2..22) and `long` (`config_id` too long for the spec
  line). There is no `range` reason: `signals` is an 8-bit mask, so an invalid signal number
  cannot be expressed (amended 2026-10-09 with Task 10).
- `signals=` lists the signals the firmware drives (`0|1|4`; `none` for a pure power
  capture). Names are never transmitted (the old name parser and its no-space pattern go
  away); the host names signal *n* `signal n`.
- A spec line with `chan=` / `markers=` and no `signals=` is refused with "firmware built
  against an older rig_marker; rebuild".
- `config=` is mandatory (a spec line without it is refused; `check_spec` always compares it
  with the manifest's `config_id`), and a key that appears twice in the boot or the spec
  record is refused: `extra_boot` / `extra_spec` must not repeat a key the library emits
  (`chip`, `sys_clk_khz`, `dwt_cyccnt`, `config`, `signals`), else the last value would win
  (amended 2026-10-10, finishing-gate review).
- **Every record the library emits starts with `\r\n`** (boot, spec, err, control lines). The
  leading CRLF terminates any partial line — an application `printf` without newline, a line
  cut by the SWD halt, a garbage byte at power-on — so records always stand on their own line.
  The host ignores empty lines.
- **Control event rule:** a line is a control event iff the line, after `clean()` (control
  characters dropped, whitespace stripped), is *exactly* `!rig,start` or `!rig,end`.
  Detection runs before the tolerant record parser. Everything else — `x!rig,start`,
  `!rig,start,1`, `!rig,started`, `!RIG,START` — is ordinary output: logged, no effect.
- Lines starting with `!rig,` are reserved for the library; INTERFACE.md says so.

### 4.2 Firmware API (`firmware/rig_marker/`, library name kept)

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

- Removed: `rig_window_*`, `rig_phase_*`, `rig_set_epoch`, `rig_phase_t`,
  `d_window`…`d_optim`, `chan_names`, `steps_per_window`, `batch`, the `win` record.
- `rig_init` configures only GPIOs whose bit is set in `signals`; bits outside the mask are
  masked away in `rig_signal_set/put`, so pins the application uses otherwise are never
  touched. Main-loop only (RP2040 read-modify-write), as today.
- Library-side idempotence: a second `rig_measure_start()` or an `end` before `start` emits
  nothing. The host still handles both (§4.3): applications may print the words themselves.
  Hence boot-mode firmware also calls `rig_measure_start()` (ignored by the host) before
  `rig_measure_end()`.
- Guidance kept: UART costs current — emit `start` before the measured work and `end` after
  it, and do not print during the span when its energy matters.
- The host build (`rig_hw_host.c`) captures UART output; `tests/test_rig_marker_host.py`
  checks the exact bytes (leading CRLF), idempotence, masking and the err record.

### 4.3 Event and banner handling on the host

Lines are processed strictly in arrival order (a `spec` and a `start` in the same read are
valid). Two boundaries are recorded on the monotonic clock the reader stamps with:

- `t_flash` — immediately before `flasher.program()`. openocd's `program` halts the old core
  first, and the new image only runs after its final `reset`. Additionally `detect()` runs
  `init; reset halt; shutdown`, so the old image is halted from detection on; whether the halt
  persists after openocd exits is a hardware check (§12). Residual risk, documented: an old
  image that reboots by itself between `t_flash` and the halt could still emit a fresh-looking
  banner.
- `t_on` — boot mode only: immediately before the measured `power_on()`.

A banner is **fresh** iff its `boot` line is stamped ≥ `t_flash` (boot mode: ≥ `t_on` for the
measured boot). Banner validation (`parse_banner` + `check_spec`) runs on each fresh `spec`;
each fresh `boot` resets the banner state. Only `!rig,` lines are reserved: a `boot` line
counts only with the record's shape (`boot,<name>,…,chip=<c>,sys_clk_khz=<int>`), `spec` and
`err,signals,…` only as the first such line after a fresh boot (amended 2026-10-09, review F1).
`rig_init` sends boot and spec back to back, so an application cannot print between them:
`boot,stage2` and `err,i2c,nack` never count (wrong shape), `spec,sensor=ok` or a second spec
line are application output as long as they are not the first such line after a fresh boot
record (wording amended 2026-10-10). `parse_banner` likewise reads the last line with the
boot record's shape, not the last line keyed `boot`.

| Situation | Action | `event` / meta action |
|---|---|---|
| any line stamped < `t_flash` (old image, stale CDC bytes) | logged only (phase `preflash`), never parsed | `ignored:before flash` for control words |
| control word after `t_flash` but before a fresh `boot` | ignored | `ignored:no fresh boot` |
| `start` (uart mode) after a fresh, valid banner, stamped ≤ `t0 + timeout_s` | measurement starts (§5.1) | `start` |
| `start` stamped after `t0 + timeout_s` | not accepted; job fails with the no-start message | `ignored:after timeout` |
| `start` (uart mode) after a fresh `boot` but before its valid `spec` | job fails "start before a valid spec line" | `error:start before spec` |
| fresh `spec` invalid | job fails at once | — |
| second `start` while measuring | ignored, warning | `ignored:duplicate start` |
| `end` while measuring | measurement ends, `end_reason = "end"` | `end` |
| `end` (uart mode) after a fresh banner, before `start` | job fails at once "end before start" | `error:end before start` |
| boot mode: lines of the unmeasured post-flash run (`t_flash` ≤ t < `t_on`) | banner validated (pre-check, §5.2); control words ignored | `ignored:before measurement` |
| boot mode: `start` while measuring | ignored, no warning | `ignored:boot mode` |
| boot mode: the measured boot's `spec`/`err` stamped after `t_on + BOOT_BANNER_S` (also read during the tail, §5.2) | not validated; the job fails with the boot-banner error | `ignored:after BOOT_BANNER_S` |
| `boot` line while measuring (DUT reset) | warning, measurement continues; the new banner is validated and a mismatch is a warning | `reboot` |
| anything after the end cut | uart.csv only (phase `post`) | — |

## 5. rig-run lifecycle

One thread runs a state machine. Two producer threads only fill queues: the UART reader
(§7.2) and the PPK2 fetcher (§7.1). Every wait in rig-run — settle sleeps, openocd runs,
boot-off pause — goes through one helper `pump(until)` that polls meter and UART every
`POLL_S = 0.02 s`, feeds the state machine and checks the cancel flag, so there is **no gap
longer than `MAX_POLL_GAP_S = 0.5 s` between meter polls** after `meter.start()`. openocd runs
via `Popen`, waited on inside `pump`, killed when its time budget runs out.

### 5.1 `start = "uart"`

1. Preflight: manifest, registry, `backend.health`, and **free disk space** on the job
   filesystem ≥ `max_duration_s · 100 000 · 5 B · 1.1 + 100 MB` (fail fast with the numbers).
   `t0 = monotonic()` at rig-run start is the base of `timeout_s`.
2. Open meter and UART (context managers). `meter.power_off()`; `uart.drain()` (stale CDC
   bytes, before the reader runs); **`uart.start()` — the one reader of this job**;
   `meter.start()`.
3. `power_on`; settle (`SETTLE_S`, via `pump`); detect chip; `t_flash`; flash
   (`program … verify reset exit`). Each openocd call gets the budget
   `min(OPENOCD_MAX_S = 60, t0 + timeout_s − now)`; the deadline is checked before detect,
   before each flash attempt and after settle; a hit fails with the step named
   ("timeout_s=60 exhausted during flash, attempt 2/3"). Step durations go into meta
   (`setup_s = {settle, detect, flash, wait_start}`).
4. **WAIT_START** until `t0 + timeout_s`: §4.3 rules; meter blocks go into the pre-start ring
   (`PRE_START_S = 2 s`). On `start` → start cut (§6) → MEASURING. Deadline → fail
   "no measurement start within timeout_s=…".
5. **MEASURING**: rig-run writes `results/.measuring` (monotonic and wall start, for rigd §5.4)
   and a provisional `meta.toml` with `end_reason = "incomplete"`. Blocks from the start cut on
   are appended to the trace writer. The end is the earliest of:
   - `end` → end cut (§6);
   - the sample count reaching `floor(max_duration_s · 100 kS/s)` (§3; sample-exact; when both happen in one
     iteration, the smaller index wins and names the reason);
   - wall-clock backstop `t_start + max_duration_s + MAX_OVERRUN_S (2 s)` →
     `end_reason = "max_duration"`, `ended_by_wall_clock = true` (the stream lost samples);
   - meter stall: no new samples for `STALL_S = 1 s` (or the fetch thread died) → error path.
6. **DRAIN / POST**: keep pumping until the trace holds the end index (`CUT_WAIT_S = 1 s` bound,
   else clamp and record `end_cut_clamped_ms`), truncate there, read UART for `TAIL_S = 0.3 s`
   more (phase `post`), `meter.stop()` (it discards undelivered data, so only now), then the
   cleanup sequence of §5.3, analysis, final meta.

### 5.2 `start = "boot"`

Steps 1–3 as above. Then **pre-check**: wait (within `timeout_s`) for a fresh, valid banner
of the unmeasured post-flash run — a wrong, silent or crashing image fails here without
spending `max_duration_s`. Then `power_off`, `BOOT_OFF_S = 0.2` via `pump`, `t_on`,
`power_on` → MEASURING starts at the sample mapped from `t_on` (§6, pending like any cut).
The trace files are created before `t_on` is taken: nothing but the stamp lies between `t_on`
and `power_on`.
`timeout_s` covers everything up to `t_on`. The measured boot's banner must arrive and
validate within `BOOT_BANNER_S = 5 s` after `t_on`, else the job fails (`job_status = error`,
the trace kept). The banner's stamp decides, not when it was read: a `spec` stamped after
`t_on + BOOT_BANNER_S` is logged as `ignored:after BOOT_BANNER_S` and never validates (§4.3). This also holds when the span ends earlier: rig-run keeps reading UART until
`t_on + BOOT_BANNER_S` before declaring the job successful. Events stamped < `t_on` are `ignored:before measurement`; `end` counts
from `t_on` on.

### 5.3 Errors, cancel, cleanup

- **Signals.** rig-run installs SIGTERM/SIGINT handlers that only set a `cancel` event (no
  exception from inside a handler). `pump` checks it every iteration and raises `Canceled` at
  a safe point (WAIT_START, MEASURING, boot waits, between openocd steps; openocd itself is
  killed). Once cleanup begins, SIGTERM/SIGINT are set to `SIG_IGN`, so a second signal cannot
  cut the power-off or the meta write; SIGKILL from rigd stays the backstop.
- **Cleanup order** on every exit path (success, `end`/limit, error, cancel):
  1. stop the meter and leave both context managers → output off, PPK2 and UART ports closed,
     reader thread joined — before any slow I/O; the meter's first, so the output is off before
     the reader join (up to its join timeout) can wait (amended 2026-10-09, review F7);
  2. finalize the trace (rewrite the `.npy` headers to the final length);
  3. write uart.csv (already streamed during the job, §8; this flushes and closes it);
  4. write `meta.toml` atomically (temp + `os.replace`) with `end_reason`
     (`end | max_duration | error | canceled`), `job_status` (`ok | error | canceled |
     analysis_error`) and the first error's message.
  Each step runs in its own `try`; the **first** exception is the job's error, later failures
  are logged and listed as `cleanup_errors` in meta. ENOSPC in the trace writer during
  MEASURING takes the error path and keeps what was written.
- **Robust traces.** Readers (`open_trace()` helper, used by analysis, `rig-analyze`,
  `rigctl check`) take the length from the file size: `(size − header_len) // itemsize`, the
  shorter of both files; a header/size disagreement is a note. A SIGKILLed job therefore
  leaves a readable trace and a provisional meta with `end_reason = "incomplete"`.
- **rigd stopping a job** (cancel, watchdog, shutdown) is two-phase and non-blocking:
  `killpg(SIGTERM)`, store `term_sent_at` and the reason on `Running`, return. A later tick
  sends SIGKILL once `TERM_GRACE_S = 5 s` passed; `_finish` (with `force_off`) runs only after
  the child has been reaped, with the stored reason. `shutdown()` sends SIGTERM to all
  groups, waits one shared `TERM_GRACE_S`, SIGKILLs survivors, then finishes each.
  `rigd.service` gets `TimeoutStopSec = 60` (≥ grace + kill wait + 4 rigs × force_off + margin,
  formula next to the constant).
- Unbounded input stays bounded: a UART line longer than `MAX_LINE_BYTES = 4096` without
  newline is emitted in pieces marked ` [cut]` (never a control word); warnings are counted per
  kind, the first `MAX_WARNINGS_IN_META = 20` distinct messages go to meta with
  `warnings_total`, logging is rate-limited; events are capped in meta (§8.2).
- Order in `rigd.shutdown()` and `_finish`: `force_off` and spool finish first, notifications
  last, so a slow notify hook never delays a power-off; the `TimeoutStopSec` budget contains no
  notification time. A child that survives SIGKILL is not finished: its job stays in
  `running/` (force_off is still attempted) and `recover()` handles it at the next start.
- The UART reader is a daemon thread joined on `stop()`; `start()` while running raises; the
  port is opened `exclusive=True`, an advisory exclusive lock (`flock`): cooperating tools
  such as rig-run and `uart_collect.py` refuse to share the port; a process that opens it
  without the lock is not stopped (amended 2026-10-09, review F8).

### 5.4 rigd watchdog (last resort)

Two stages, both regular limits being enforced inside rig-run where data is saved:

- not measuring yet (no `results/.measuring`): kill at `spawn + timeout_s + START_GRACE_S (60)`;
- measuring: kill at `t_measuring + max_duration_s + POST_BASE_S (120) +
  POST_FACTOR (0.25) · max_duration_s` (analysis time grows with the span).

## 6. Time base, synchronisation and achievable accuracy

**Facts.** The PPK2 samples at a fixed 100 kS/s; no per-sample host timestamp exists.
`PPK2_MP`'s fetch thread hands data over in 0.1 s blocks, silently drops blocks older than
10 s, and `get_samples(b'')` fabricates a sample from an empty buffer. UART lines arrive through
the Debug Probe's USB-CDC bridge. Today's reader stamps a line up to 200 ms late
(`ser.read(4096)` with `timeout=0.2`) and gives all lines of a chunk one stamp.

**Fixes.** (a) Own PPK2 fetch thread (§7.1): raw `PPK2_API.get_data()` reads, each stamped
with `time.monotonic()` right after the read, queued unbounded (the consumer polls every
20 ms; a stall is detected, §5.1), no silent dropping, empty reads never decoded. (b) UART
reader reads `max(1, in_waiting)` with `timeout=0.01`, one stamp per completed line.

**Mapping.** For each fetched raw read *k* the host knows the cumulative sample count after it
(`N_k`) and its stamp `t_k`. Every sample was acquired before it was read, so
`o_k = t_k − N_k · DT` is an upper bound of the stream's start offset. The estimate for an event
at `t_e` is `o = min o_k` over reads with `t_k ∈ [t_e − SYNC_WINDOW_S, t_e + SYNC_WINDOW_S]`
(`SYNC_WINDOW_S = 2 s`), so the cut waits until reads after the event exist. Event sample
`= round((t_e − TX_S − o) / DT)`, `TX_S` = transmission time of the control line at 115200 Bd
(~1.1 ms).

**Pending cuts.** An event's sample index is normally *ahead* of the samples received when the
line arrives (USB/fetch latency). Cuts are therefore pending targets: the start cut discards
incoming samples until the index, then writes from exactly that sample; the end cut keeps
appending until the index (§5.1 step 6). Clamping happens only when the bounded wait expires
(start below the pre-start ring, or `CUT_WAIT_S`), recorded as `start_cut_clamped_ms` /
`end_cut_clamped_ms`; `rigctl check` flags any clamp.

**Error budget (two-sided, to be confirmed on hardware).** `e = L_uart − L_ppk,min ±
residual ± drift`: probe CDC latency of the line (one-sided late, typ. 1–10 ms), minus the
minimal PPK2 read latency captured by the envelope (one-sided early), the residual from read
granularity (raw reads, a few ms), PPK2-vs-host drift inside the window (≤ 100 ppm · 2 s =
0.2 ms). Expected: a few ms. The `max_duration_s` end is sample-exact. Signal edges inside the
span stay sample-exact (10 µs); the cut only matters for span totals (energy, duration).

**Measurement of the accuracy.** The selftest firmware raises its first edge exactly 50 ms
after emitting `start` and emits `end` exactly 50 ms after its last edge; the selftest check
derives `sync_start_error_ms = 50 − t_first_rise_ms` and `sync_end_error_ms = (duration_ms −
t_last_fall_ms) − 50` (signed, positive = cut late) from `channels.csv` and fails beyond
±`SYNC_TOL_MS = 20`. Users who need a sample-exact span drive one of their own signals
at start/end and evaluate its edges (documented, no reserved signal).

**Stream continuity.** Lost samples (USB) raise the offset estimate. meta records
`stream_gap_ms = o_end − o_start` (signed) and the envelope spread; `o_end` is evaluated at the
monotonic time of the end cut — the `end` line's stamp, the stamp of the read that delivered
the `max_duration` sample, or the latest read at the wall-clock backstop — never at a time
rebuilt from the received sample count (that lies early by the lost duration, where the
envelope still sees the reads before the loss; amended 2026-10-10); `rigctl check` fails on
`|stream_gap_ms| > max(20 ms, 100 ppm · duration)` (a large negative value is no less suspect)
and on `ended_by_wall_clock = true`. This cannot resolve gaps below a few ms; the
statement is documented. The ±`SYNC_WINDOW_S` (2 s) lower envelope can also underreport a loss
within roughly the last window before the end cut (and at the wall-clock backstop), because
reads before the loss keep the minimum low: `stream_gap_ms` is a lower bound there.

## 7. Device interfaces (`rig/backends.py`)

### 7.1 Meter

```python
@dataclass(frozen=True)
class Block:
    current_uA: np.ndarray   # float32
    bits: np.ndarray         # uint8, bit n = signal n
    t_read: float            # monotonic stamp of the raw read
    n_total: int             # cumulative samples after this block

class Meter(Protocol):
    def power_on(self) -> None: ...
    def power_off(self) -> None: ...
    def start(self) -> None: ...
    def poll(self) -> list[Block]: ...     # non-blocking; raises if the fetch thread died
    def stop(self) -> None: ...            # discards undelivered data
    def collect(self, seconds: float) -> tuple[np.ndarray, np.ndarray]: ...   # hand tools
```

`Ppk2Rig` keeps `_PPK2(PPK2_MP)` for open/close/calibration but runs its own fetch thread on
`PPK2_API.get_data` (no `PPK_Fetch`); `poll()` decodes only non-empty reads with
`get_samples`. `collect()` is reimplemented on `poll()` for `smoke_ppk2.py` / `drift.py`.

### 7.2 UART

```python
@dataclass(frozen=True)
class UartLine:
    text: str
    t_mono: float
    t_wall: float

class UartSource(Protocol):
    def drain(self) -> None: ...
    def start(self) -> None: ...             # once per job
    def poll(self) -> list[UartLine]: ...    # raises if the reader thread failed
    def stop(self) -> list[UartLine]: ...    # remaining lines; joins the thread
```

`read_for()` goes away (`uart_collect.py` has its own reader).

## 8. Results (`<job>/results/`)

| File | Content |
|---|---|
| `trace_current_uA.npy`, `trace_bits.npy` | the span, float32 µA and uint8 bits (bit n = signal n), streamed to disk; headers rewritten with the final length at cleanup; readable by file size if not (§5.3) |
| `channels.csv` | schema 2, one row per `signal 0`…`signal 7` plus `total` (§8.1) |
| `uart.csv` | `phase,t,line,event`; phase `preflash`/`pre`/`measure`/`post`; streamed (flushed per poll) |
| `meta.toml` | provenance as today + §8.2; provisional at measurement start, final at cleanup |
| `run.log` | as today |

Removed: `trace_<n>.npz`, `energy.csv`, profile files, `agg` rows. Disk: ~1.8 GB per hour of
span (≤ 7.2 GB at 4 h); deployment docs say so. Retention: `spool.TRACE_GLOBS =
("results/trace_*.npy", "results/trace_*.npz")` — old traces keep being pruned.

### 8.1 channels.csv (schema 2)

`schema, signal, driven, edges, n_high, t_high_us, t_high_total_us, e_high_uJ,
e_high_total_uJ, i_high_uA, duty_pct, t_first_rise_us, t_last_fall_us, e_high_median_approx`

- `signal` = `signal 0` … `signal 7`, `total`. `driven` = yes/no from the spec line.
- Times are relative to the measurement start. `t_high_us` / `e_high_uJ` are medians over the
  complete high intervals; intervals clipped at the span ends are not counted.
- Row `total` covers the whole span: `e_high_total_uJ` = span energy, `t_high_total_us` = span
  duration, `i_high_uA` = mean current; other columns empty. Written even with `signals=none`.
  meta mirrors `energy_uJ` and `i_mean_uA`.
- The analysis streams over the memory-mapped trace in blocks (`ANALYSIS_BLOCK = 10⁷`
  samples) with carry-over across block borders (open interval, last level). Interval widths
  are integer sample counts; width medians are exact. Per-interval energies are kept exactly
  (float32) up to `MAX_EXACT_INTERVALS = 10⁷` per signal; beyond that the signal switches to a
  fixed log-spaced histogram (64 bins per decade, 1e-6…1e9 µJ) and its energy median is
  approximate, flagged in the last column `e_high_median_approx` (memory bounded per signal).
- A driven signal without edges is a **note**, not an error.

### 8.2 meta.toml additions

```toml
start_mode = "uart"
end_reason = "end"                               # end | max_duration | error | canceled | incomplete
job_status = "ok"                                # ok | error | canceled | analysis_error
measurement_start = "2026-10-09T10:00:01.234"   # wall clock of the start sample
measurement_end   = "2026-10-09T10:00:31.240"
start_sample = 123456                            # index in the PPK2 stream
duration_s = 30.006                              # samples / rate, exact
max_duration_s = 120
timeout_s = 60
energy_uJ = 1234.5
i_mean_uA = 12.3
stream_gap_ms = 0.4
start_cut_clamped_ms = 0.0                       # only present when clamped
setup_s = { settle = 1.0, detect = 0.9, flash = 3.2, wait_start = 0.4 }
events_total = 2                                 # [[events]] capped at 100, full list in uart.csv
[signals."signal 0"]
ppk2 = "D0"
gpio = "GP2"                                     # from registry logic_map
driven = true
[[events]]
t = "2026-10-09T10:00:01.236"
phase = "pre"
line = "!rig,start"
action = "start"
```

## 9. rigctl, rig-analyze, selftest, registry, hand tools

- `rigctl check <job>`: generic verdict — required files present (meta.toml, channels.csv,
  uart.csv; both trace files absent is the note "raw trace pruned (trace_retention_days)",
  one of them absent fails; amended 2026-10-09, review F2); `end_reason ∈ {end,
  max_duration}`; `job_status = ok`; not `ended_by_wall_clock`; no cut clamp; `|stream_gap_ms|`
  within tolerance; channels.csv schema 2. Notes (not failures): driven-but-quiet signals, ignored events, reboots. A meta
  without `end_reason` → "result from an earlier rig version; not checkable"; `incomplete` →
  "incomplete (process killed); trace readable up to N samples".
- `rig-analyze <job>`: recomputes channels.csv from the stored trace (generic, no `--profile`).
- `rigctl selftest <rig> [--runs N=5] [--wait S]`: submits N single-span jobs pinned to the rig,
  waits for all, checks each and the spread across them. `--repeats` is gone (argparse error).
- **Selftest firmware** (`firmware/rig_selftest.c`, generic): `rig_init` (all eight signals),
  100 ms, `rig_measure_start()`, 50 ms, then `FRAMES = 20` frames of 100 ms: all eight
  signals rise in one `rig_signal_put(0xFF, 0xFF)`, a float (or `RIG_WORK_INT` integer) load
  runs, signal *n* falls after (n+1) ms (signal 7 = 8 ms, the load ends with it), idle to 100 ms;
  50 ms after the last fall `rig_measure_end()`; then idle forever. Manifest: `max_duration_s =
  10`, `timeout_s = 60`.
- Selftest checks per job: each signal exactly `FRAMES` complete pulses; median width (n+1) ms
  ±max(1 %, 20 µs); common rise of all eight within 10 µs; signed sync errors within ±20 ms;
  `end_reason = "end"`; no clamp; stream gap in tolerance. Across jobs: median `e_high_uJ` of
  signal 7 inside the registry band (if set), spread ≤ `selftest_spread_pct` (default 0.5 %).
- Registry: `selftest_e_step_uJ` is rejected ("renamed selftest_e_frame_uJ; recalibrate");
  `selftest_e_frame_uJ = [lo, hi]` optional; `logic_map` keeps the physical keys `d0`…`d7`. The
  bands in `rigs.toml.example` are removed until measured on hardware.
- `rig/synth.py` generates the selftest frame pattern (no phases, no training).
- Hand tools: `drift.py` becomes generic (mean current, window energy, per-signal `e_high_uJ`
  for `--signals`; CSV columns `signal_<n>_…` because headers avoid spaces, display text
  `signal n`); `smoke_ppk2.py`, `uart_collect.py`, `flash.py` lose training wording; a `--help`
  smoke test covers each.

## 10. Fake backend and tests

The fake meter has a sample clock driven by real monotonic time (never scaled; under
`RIG_RUN_FAST` the fake shortens its firmware timeline instead, e.g. fewer frames, short
detect/flash) and delivers in 10 000-sample
blocks with a configurable delivery lag (default 120 ms behind the UART stamps) and occasional
empty polls; the fake UART emits banner, events and output keyed to that clock. So a `start`
can arrive in the same read as `spec`, and cuts are pending as on hardware. Modes
(`RIG_FAKE_MODE`): `ok`, `no-start`, `no-end` (ends by `max_duration_s`), `early-start` (start
in the same read as spec), `end-first`, `dup-start`, `lookalike` (control words inside or
appended to ordinary lines, wrong case), `stale-image` (old image emits boot/spec/start/end
before `program`), `partial-line` (unterminated output / garbage byte before boot), `reboot`,
`bad-spec`, `old-spec` (chan=), `boot-silent`, `boot-silent-after-cycle`, `hw-fail` (meter
raises mid-span), `meter-stall` (polls empty from some point on), `uart-fail`, `hang`, plus
`unhealthy`, `wrong-chip`, `config-mismatch`, `quiet` (driven signal without edges). 

Tests (all `uv run pytest`): manifest (new keys, rejected old keys, bounds); protocol detection
table; reader stamps per line; `Ppk2Rig.poll` never decodes empty reads (stub with real
`get_samples`); fetch-thread death raises; mapping/offset estimate with synthetic latency and
both signs; pending cuts exact under delivery lag; trace writer header rewrite, readable after
simulated kill; streaming channel analysis equals the in-memory reference on block-straddling
pulses; run state machine for every mode; both end paths; boot mode incl. pre-check and banner
bound; openocd budget vs `timeout_s`; SIGTERM in each state and twice; cleanup order and
`cleanup_errors`; disk-space preflight; rigd: two-stage watchdog, non-blocking SIGTERM→SIGKILL,
shared shutdown grace, rig free and `force_off` after every end, retention of `.npy` and
legacy `.npz`; rig_marker host build; selftest checks incl. sync error and cross-job spread;
`rigctl selftest --runs`; `rigctl check` / `rig-analyze` on new, incomplete and legacy results;
e2e through rigd with the fake for a generic job (all eight signal names in channels.csv and
meta); rig-remote with the new default paths and the old-env-file message; installer stage
gate; name allowlist check (§11.4).

## 11. De-training, renaming, migration

### 11.1 Removed code
`rig/profiles/` (whole package), `rig/capture.py` repeat model, training parts of
`rig/synth.py`, `rig/selftest.py` phase checks, `win`/phase handling and the channel-name
parser in `rig/uart.py`, `tests/test_train_records.py`, `test_analysis.py`, `test_check.py`,
`test_profiles.py`, `test_capture.py` (replaced by generic tests).

### 11.2 Names
`pyproject.toml`: `name = "hil-energy-rig"`, description "Host-side spooler and executor for a
hardware-in-the-loop energy and latency rig", version 0.5.0 (also `rig/__init__.py`);
`uv lock` regenerated. Visible signal names `signal 0`…`signal 7` in CSV, meta, CLI output,
examples and firmware docs; `D0..D7` and `GPn` stay only where wiring is described (INTERFACE.md
and WIRING.md mapping table, registry `logic_map`, meta `signals.*.ppk2/gpio`).

### 11.3 Paths and migration
| Old | New |
|---|---|
| `/opt/odt-energy-rig` | `/opt/hil-energy-rig` |
| `/etc/odt-rig/` (rigd.toml, telegram.token, install.env) | `/etc/hil-energy-rig/` |
| `/etc/profile.d/odt-rig.sh` (`deploy/odt-rig.sh`) | `/etc/profile.d/hil-energy-rig.sh` |
| `udev/70-odt-rig.rules` | `udev/70-hil-energy-rig.rules` |
| client `~/.config/odt-rig/rig.env` | `~/.config/hil-energy-rig/rig.env` |
| `INTERFACE-419.md` | `INTERFACE.md` |

- **Bootstrap gate.** Stage 2 runs only when the script itself lives in the new `DEST`
  (`RIG_INSTALL_STAGE = 2` *and* resolved script dir = `$DEST/deploy`). An old `rig-install`
  that hands over from `/opt/odt-energy-rig` therefore lands in the new script's stage 1, which
  clones into `/opt/hil-energy-rig`, checks out the same ref and re-execs from there. Tested.
  The 0.5.0 bump auto-tags (release.yml), so `sudo rig-install` is the upgrade trigger.
- **Registry migration:** `selftest_e_step_uJ` lines in the live `rigs.toml` — the file
  `rigd.toml`'s `registry` names (an absolute path; relative paths are rejected), resolved with the new venv as the config check loads it
  (the default path only while no `rigd.toml` exists; amended 2026-10-10) — are commented out by a
  TOML-aware Python step (brackets in comments/strings handled); the result must parse and
  equal the old registry minus that key, else the install aborts before restarting rigd; the
  file is replaced atomically with a dated backup.
- **Stage-2 migration** (idempotent): copy `rigd.toml`, `telegram.token` (mode/owner kept) from
  the old config dir when the new file does not exist; rewrite the old install path inside the
  copied `rigd.toml`; write the new `install.env`; remove the old udev and profile.d files
  only right after their replacements are installed (udev: before the rules reload), so an
  abort earlier in stage 2 leaves the old install working (amended 2026-10-09, review F3);
  relink `rig-install`/CLI symlinks to the new venv. The old `/opt` checkout is left in place
  with a printed hint (no `rm -rf` by the installer).
- **Client.** If the new env file is missing but the old one exists, `rig-remote` stops with
  "found old env file at <old>; move it: mkdir -p <new dir> && mv <old> <new>" (no silent
  fallback). `rig-remote doctor` fails when `RIG_RIGCTL` points into the old install path.
- systemd units (`TimeoutStopSec = 60`, §5.3), `rig/config.py` default, `rig-telegram`,
  `rig-version-check`, client defaults and READMEs use the new paths. `/srv/rig/spool` and the
  groups `rigusers`/`rigd` are unchanged.

### 11.4 Remaining name dependencies — allowlist (verified by a test)
A test greps `git ls-files` names and contents case-insensitively for
`odt|ondevicetraining|INTERFACE-419|train_steps` and fails on anything outside this list:

- GitHub repository `es-ude/odt-energy-rig`: `deploy/install.sh` `REPO=`, `client/README.md`
  clone URL (and the `origin` of existing checkouts, used by `rig-version-check`). Renaming the
  repository requires an explicit order; GitHub redirects after a rename.
- Migration code naming the old paths: `deploy/install.sh` (stage-2 migration and bootstrap),
  `client/rig-remote` (old-env-file message, doctor check), `deploy/INSTALL.md` (migration
  section), this spec and its plan (§11.3 table only).
- Not modified: git history; binary `logs/*.npz` (no readable name strings found).
- External, reported only: firmware in other repositories that uses the old rig_marker API must
  be ported; a bundle-builder script in the training project that writes old manifests stops
  working.

### 11.5 Historical documents
Training-specific historical specs/plans are deleted (git history keeps them):
`specs/2026-09-06-benchmark-firmware-design.md`, `plans/2026-09-06-benchmark-rig-side.md`,
`specs/2026-09-24-neutral-core-profiles-design.md`, `plans/2026-09-24-neutral-core-profiles.md`,
`specs/2026-09-09-run-mode-design.md`. The others (spooler, install, rig-remote) are kept with
name references neutralised. `docs/DESIGN.md`, `README.md`, `INTERFACE.md`, `WIRING.md`,
`deploy/INSTALL.md`, `client/README.md` are rewritten for the new model.

## 12. Hardware checks that remain after this branch

1. Measured UART-cut accuracy (`sync_*_error_ms`) on RP2040 and RP2350 rigs; the number goes
   into INTERFACE.md, `SYNC_TOL_MS` adjusted if needed.
2. Own PPK2 fetch thread: CPU load and no loss over ≥ 1 h; `stream_gap_ms` behaviour.
3. Boot mode: power-cycle after flash boots the new image; inrush visible; banner timing.
4. Selftest bands `selftest_e_frame_uJ` and cross-job spread per rig (new firmware).
5. Long span (≥ 1 h): disk throughput, analysis time vs. `POST_FACTOR`.
6. SIGTERM cancel on hardware leaves the PPK2 clean for the next job.
7. Installer upgrade on the workstation (bootstrap gate, `/etc` migration, symlinks).

## 13. Review record (first draft → this version)

Plan review (Codex `gpt-6.1-sol`, 2026-10-09), approved fixes: boot-banner check at short spans,
bounded warnings, start-after-deadline rejected, stall vs. end-cut precedence, bounded UART
lines, shutdown order (power before notifications), unreaped children stay in `running/`,
firmware spec truncation never cuts `signals=`, TOML-aware registry migration, histogram
fallback for energy medians, `reset halt` on detect.


Confirmed by the adversarial spec review and integrated: stale-image output before flashing
(§4.3 `t_flash`), pending cuts under block delivery (§6), meter starvation during openocd
(§5 `pump`), empty-read sample fabrication and silent drops in `PPK2_MP` (§7.1), stall and
wall-clock backstop (§5.1), two-stage rigd watchdog and openocd budgets (§5.1, §5.4),
non-blocking SIGTERM→SIGKILL and shared shutdown grace (§5.3), signal-safe cleanup order and
atomic meta (§5.3), readable traces after a kill (§5.3), boot-mode pre-check and banner bound
(§5.2), leading CRLF on every record (§4.1), two-sided error model (§6), stream continuity
instead of a time-based loss percentage (§6), retention of legacy traces and disk preflight
(§5.1, §8), exact streaming medians (§8.1), installer bootstrap gate and client migration
(§11.3), `drift.py` (§9), name allowlist test (§11.4), `total` row definition (§8.1), uart.csv
streaming and event cap (§8).
