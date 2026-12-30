# hil-energy-rig — Measurement Job Spooler Design

Status: **approved** (design review Leo + Claude, 2026-09-02); §4–§6 and §8
revised 2026-10-09 for UART-controlled measurement spans and the generic rig
(spec `docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md`);
targets, ELF architecture and selftest dry-run follow
`docs/superpowers/specs/2026-12-28-rp2350-riscv-stm32-targets-design.md`.
Scope: host-side orchestration for the HIL energy/latency rig(s) on the lab
workstation. The firmware under test is built by the submitters and out of
scope here; its contract with the rig is `INTERFACE.md`. Empirical contracts
below are sourced from the 2026-09-02 discovery report (see `logs/` in this
repo) and the 2026-10-09 spec.

## 1. Goals and constraints

- Multiple submitters (students with SSH accounts on the workstation) within
  ~3 weeks of this design; multiple rigs (PPK2 + Debug Probe + Pico) soon after.
- Workstation is reachable only inside the uni network / via VPN; jobs must
  survive client disconnects and be fetched later.
- Submitters build firmware themselves: a job carries a prebuilt `.elf` plus a
  manifest. The workstation is a pure measurement executor.
- The executor is scheduler-agnostic; the group plans a Slurm rollout and this
  spooler will migrate onto it (Appendix A). The spool layer is deliberately
  thin and disposable; registry, job contract, and executor are the durable parts.

## 2. System overview

Entry points in this uv project (repo adopted from the 2026-09-01 rig
bring-up; `measure.py` + `rig/` were refactored into the executor):

| Entry point | Role |
|---|---|
| `rigd` | daemon (systemd, dedicated user): consumes the queue, allocates rigs, watchdog, health, notifications |
| `rigctl` | CLI on the workstation: `submit` / `list` / `status` / `cancel` / `check` / `selftest` / `version` |
| `rig-run` | executor: (rig-id, job-dir) → measurement → results written into the job-dir |
| `rig-analyze` | recomputes `channels.csv` of a finished job from its stored trace |

Clients install nothing. Submit = `rsync` the bundle into per-user staging +
`ssh <ws> rigctl submit <dir>`; fetch = `rsync` from `done/`.
`client/rig-remote` wraps exactly these commands in one bash script (ssh +
rsync only), so the client side still installs nothing.
Only the `rigd` user (and leo) can access the USB devices; submitters never touch hardware —
they only talk to the queue.

## 3. Rig registry and device identity

`/srv/rig/registry/rigs.toml`, writable by root/leo only — the single source
of truth for "which node is wired how":

```toml
[rig-a]
dut          = "rp2040"            # matching key for jobs
probe_serial = "E6647C740353882E"  # CMSIS-DAP serial (present 2026-09-15)
ppk2_serial  = "D1B1D4A83E57"
wiring       = 1                   # bumped on every rewiring; stamped into results
logic_map    = { d0 = "GP2", d1 = "GP3", d2 = "GP4", d3 = "GP5", d4 = "GP6", d5 = "GP7", d6 = "GP8", d7 = "GP9" }
notes        = "Pico (RP2040), 3V3 pin 36 -> PPK2 VOUT + logic VCC, connected 2026-09-15"
# selftest_e_frame_uJ = [lo, hi]   # optional band for rigctl selftest (Arm runs only)
# selftest_spread_pct = 0.5        # optional, default 0.5
# openocd_interface = "interface/cmsis-dap.cfg"   # optional, this is the default
# openocd_target    = "target/rp2040.cfg"         # optional, default: the cfg of the dut
```

| Key | Default | Rule |
|---|---|---|
| `dut` | required | a key of the target table below, else the registry is refused with the list of known duts |
| `probe_serial` | required | becomes openocd's `adapter serial` (for an ST-Link the 24-character uppercase hex iSerial) |
| `openocd_interface` | `interface/cmsis-dap.cfg` | non-empty string; openocd config of the debug probe |
| `openocd_target` | the dut's cfg | non-empty string; replaces only the cfg path. The recipe (core check, extra `-c`) still follows the `dut` |

**Target table** (`rig/targets.py`, pure data used by registry, manifest and
flashing):

| `dut` | openocd target cfg | ELF arches | core in openocd's examine line | adapter speed (kHz) | extra `-c` before / after the cfg |
|---|---|---|---|---|---|
| `rp2040` | `target/rp2040.cfg` | arm | `Cortex-M0+` | 5000 | none |
| `rp2350` | `target/rp2350.cfg` | arm, riscv | `Cortex-M33` (RISC-V: the active-core echo, §6) | 5000 | before: `set USE_CORE {cm0 cm1 rv0 rv1}` |
| `stm32f4x` | `target/stm32f4x.cfg` | arm | `Cortex-M4` | none, the cfg manages it | after: examine-end override (§6) |
| `stm32f7x` | `target/stm32f7x.cfg` | arm | `Cortex-M7` | none, the cfg manages it | after: examine-end override (§6) |

STM32 is prepared only and not tested on hardware: there are flash recipes,
registry keys and a wiring checklist (`WIRING.md` §8), but no STM32 rig, no
ST-Link discovery or health check in `rigd` and no STM32 firmware backend.

`logic_map` keeps the physical keys `d0`…`d7` (PPK2 inputs); the host names
the signal on `Dn` `signal n` everywhere a human reads it, and results record
both (`meta.toml` `[signals."signal n"]` with `ppk2` and `gpio`).

Since 2026-09-15 the workstation has four rigs, named in connection order:
rig-a Pico (RP2040), rig-b Pico 2 (RP2350), rig-c Pico W (RP2040), rig-d
Pico 2 W (RP2350), each with its own probe and PPK2 and the same GP2..GP9 →
D0..D7 wiring. Jobs in `done/` from before that date carry `rig_id = "rig-a"`
for the Pico 2; their `meta.toml` records `dut` and both serials. The W boards
share the `dut` key with their base board, so a job that must run on a
specific board pins `rig_id` in its manifest.

- **Device resolution at runtime, by USB VID/PID + serial + interface number —
  never cached ttyACM numbers** (they wander between plug events). The PPK2
  exposes two CDC interfaces with the same serial; only the one with the lower
  `bInterfaceNumber` is the measurement port. The probe exposes one CDC tty
  (UART bridge); its CMSIS-DAP function is raw USB, not a tty.
- udev rules move from `plugdev`+`uaccess` to `GROUP="rig", MODE="0660"`
  (`uaccess` is seat-bound and does not apply to a daemon) and match
  `ID_USB_INTERFACE_NUM` so symlinks are unambiguous per function.
- **Verification over assumption**: board swaps are silent and two different
  probe serials were observed on 2026-09-01. `rig-run` verifies the detected
  chip against the registry `dut` and the probe serial against
  `probe_serial`; any mismatch aborts the job with a clear error instead of
  silently measuring the wrong hardware.
- **Health check** (daemon start + before every claim): probe present per
  serial, PPK2 responds (output stays off). An unhealthy rig goes
  `unavailable` (in-memory), fires a notification on the healthy→unhealthy
  transition, and is retried every few minutes; its jobs simply stay queued
  while other rigs keep working. The probe check only finds Debug Probes, so
  a rig with an ST-Link reports "probe ... not on the bus".

## 4. Job contract and spool layout

```
/srv/rig/
  registry/rigs.toml
  spool/
    staging/<user>/            # rsync target, 0700, owned by the user
    queue/<job-id>/            # waiting (FIFO by job-id)
    running/<rig-id>/<job-id>/ # exactly one job per rig
    done/<job-id>/
    failed/<job-id>/           # incl. canceled; error.txt states why
  logs/rigd.log
```

**The directory location IS the job status** — there is no status file that
could diverge. `rigctl status`/`list` only read the filesystem. Lifecycle:
`queue → running → done | failed`. `rigctl cancel`: queued job → `failed/`
with a note (an atomic rename; if `rigd` claims the job first, `rigctl`
reports that and the user cancels again); running job → `rigctl` drops a
`cancel.request` file into the job dir, `rigd` sees it on its next tick and
stops the job (§5), PPK2 output off, → `failed/`. Submitters never signal
`rigd`'s processes directly.

Job-ID: `YYYYMMDD-HHMMSS-<user>-<4hex>` — sortable, so FIFO comes for free.

**Retention:** job directories in `done/` and `failed/` are kept; only the
raw traces (`results/trace_*.npy`, and `trace_*.npz` of jobs from before
v0.5.0 — the one thing that grows: ~1.8 GB per hour of measurement span, up
to 7.2 GB for a 4 h job) are deleted by `rigd`'s health sweep once older than
`trace_retention_days` (rigd.toml, default 30, 0 = keep forever). Submitters
who need the raw evidence rsync it out within that window. `channels.csv`,
`meta.toml`, `uart.csv` and `run.log` stay, so every job remains auditable.

Two files with distinct authorship in every bundle:

```toml
# manifest.toml — written by the SUBMITTER (INTERFACE.md §5)
[firmware]
elf       = "firmware.elf"
git_sha   = "…"               # provenance, mandatory
config_id = "my_benchmark"    # must equal the firmware's spec line

[rig]
dut = "rp2350"                # matching requirement
# rig_id = "rig-b"            # optional: pin a specific rig (rig-b = Pico 2)

[measurement]
max_duration_s = 120          # mandatory, [1e-5, 14400]: upper bound counted from the measurement start
timeout_s      = 60           # mandatory, int (0, 3600]: rig-run start -> measurement start
# start        = "uart"       # optional: "uart" (default, firmware sends !rig,start) | "boot"
# note: the PPK2 sample rate is fixed (100 kS/s) and therefore not a job
# parameter; the effective rate is recorded in results/meta.toml
```

One job is one measurement span. Keys of earlier versions are rejected with
the replacement named: `repeats` / `seconds_per_repeat` ("one span per job;
set max_duration_s"), `profile` / `n_steps` ("analysis profiles were removed;
the rig is generic"); any other unknown key in `[measurement]` is rejected too,
so a typo never silently becomes a default.

```toml
# job.toml — written by the SYSTEM (rigctl/rigd)
job_id = "20260902-141503-leo-a3f1"
submitter = "leo"
submitted = "…"   started = "…"   finished = "…"
rig_id = "rig-b"
wiring = 1                    # stamped from the registry
rigd_version = "0.5.0"
```

`rigctl submit` validates (mandatory manifest fields and the bounds above,
`.elf` present and a plain filename, `dut` known in the registry, a pinned
`rig_id` present in the registry with that same `dut`, no symlinks, none of
the system-written names `results/ job.toml error.txt cancel.request`
present) and that the ELF header names an architecture the `dut` runs (else
for example `elf is riscv, rp2040 runs arm only`; rig-run does not check
again), changes the bundle's group to the queue's group and enforces
`g+rwX` on it (files made under the user's `0700` staging dir carry the
user's primary group, which `rigd` is not in), assigns the job-id, and
**renames atomically** from staging into `queue/` — a half-uploaded bundle
can never be claimed because `rigd` never looks at `staging/`; `submit` is the
user's explicit "upload complete".

Results, written by `rig-run` into the job dir:

```
results/
  trace_current_uA.npy  # the span: float32 uA, streamed to disk; header rewritten
  trace_bits.npy        # with the final length at cleanup; uint8, bit n = signal n
                        # (deleted by rigd after trace_retention_days, default 30)
  channels.csv          # schema 2: one row per signal 0 .. signal 7 plus total
  uart.csv              # phase,t,line,event; streamed (flushed per poll)
  meta.toml             # provenance (chip, serials, sys_clk, ppk2-api version,
                        # wiring, timestamps) + arch, start_mode, end_reason, job_status,
                        # measurement_start/_end, duration_s, energy_uJ, stream_gap_ms,
                        # setup_s, events; provisional at measurement start, final at cleanup
  run.log
```

Readers (`open_trace()`, used by the analysis, `rig-analyze` and `rigctl
check`) take the trace length from the file size, so a job killed hard still
leaves a readable trace and a provisional `meta.toml` with `end_reason =
"incomplete"`.

## 5. rigd

Single process, systemd unit (`User=rigd`, `Restart=on-failure`), **no
database — the spool filesystem is the entire state**, which makes every
restart trivially correct.

- **Loop (polling, ~2 s):** read queue sorted by job-id (= FIFO). For every
  idle, healthy rig: take the oldest matching job (`dut` match, or forced
  `rig_id`), claim via atomic rename into `running/<rig-id>/`, spawn
  `rig-run` in its own process group. One job per rig; rigs run in parallel.
  A queued job whose manifest no longer parses goes to `failed/` with the
  reason instead of being skipped forever; a claim whose spawn fails goes to
  `failed/` too — nothing may sit in `running/` untracked.
  No inotify — with job runtimes in minutes, polling is simply more robust.
- **Limits live in rig-run** (`timeout_s`, `max_duration_s`), where the data
  can still be saved. The rigd **watchdog** is the last resort, in two stages:
  before the measurement starts (no `results/.measuring` yet) it kills at
  `spawn + timeout_s + START_GRACE_S (60 s)`; while measuring at
  `t_measuring + max_duration_s + POST_BASE_S (120 s) + POST_FACTOR (0.25) ·
  max_duration_s` (the analysis time grows with the span).
- **Stopping a job** (cancel, watchdog, shutdown) is two-phase and never
  blocks the loop: `killpg(SIGTERM)`, remember when and why, return. rig-run
  handles SIGTERM at a safe point and runs its cleanup (§6). A later tick sends
  SIGKILL once `TERM_GRACE_S = 5 s` passed; the job is finished — PPK2 output
  off via `force_off`, → `failed/` + `error.txt` with the stored reason — only
  after the child has been reaped. `shutdown()` sends SIGTERM to all groups,
  waits one shared grace period, SIGKILLs survivors, then finishes each;
  `rigd.service` has `TimeoutStopSec = 60` to cover that. The PPK2-off step
  runs after *every* job end, however it ended — the DUT is guaranteed
  unpowered between jobs.
- **Crash recovery at startup:** anything still in `running/` is by
  definition dead → PPK2 outputs of the affected rigs off, job → `failed/`
  ("rigd restart during run"). Measurements are not resumable by design: the
  partial trace stays readable as evidence, but the job is failed;
  resubmitting costs one command.
- **Notifications:** a configurable **notify hook** in `rigd.toml` — a shell
  command receiving event type + rig + short text, so the channel lives in
  config, not code. Shipped hooks: `rig-telegram` (default; a bot token and a
  chat id, no mail infrastructure) and `rig-mail` (sendmail/msmtp, needs a
  relay the uni network accepts). Debounced:
  one message per healthy→unhealthy transition, not per retry; also fired on
  job-failure streaks. `rigd` cannot report its own death: systemd
  `OnFailure=rig-notify@%n.service` fires the same hook when restarts are
  exhausted.

## 6. rig-run

The DUT controls the measurement over UART (`INTERFACE.md` §3): the firmware
sends `!rig,start` when the work to measure begins and `!rig,end` when it is
done; `max_duration_s` bounds the span. rig-run knows no application model:
it measures current and all eight signals inside the span and writes the same
figures for every signal (`channels.csv`).

Invocation: `rig-run --rig <rig-id> <job-dir>` (rig-id alternatively via
environment — exactly the later Slurm prolog interface). Reads registry +
manifest, writes `results/` into the job dir, exit code is the verdict. It
knows nothing about queue or spool and stays hand-invocable (the smoke-test
path).

**Structure.** One thread runs a state machine; two producer threads only fill
queues: the UART reader (one stamp per completed line, `exclusive=True` port)
and the PPK2 fetch thread (each raw read stamped and queued, nothing dropped,
empty reads never decoded). Every wait — settle, openocd, boot-off pause —
goes through one `pump()` that polls meter and UART every 20 ms, feeds the
state machine and checks the cancel flag, so the meter is never starved for
more than 0.5 s. openocd runs as a child process waited on inside `pump()` and
killed when its time budget runs out.

**`start = "uart"` (default):**

1. **Preflight:** manifest, registry, backend health, and free disk space on
   the job filesystem ≥ `max_duration_s · 0.55 MB + 100 MB` (fail fast with the
   numbers). The rig-run start is the base of `timeout_s`.
2. **Open devices:** resolve PPK2 and probe by VID/PID + serial + interface
   number; open the PPK2 with **stop + drain first** (it keeps streaming after
   killed jobs; a stale stream kills the next session with a decode error),
   output off as the defined starting state. Drain the UART actively
   (`reset_input_buffer()` is not enough — the CDC bridge buffers across jobs),
   start the one UART reader of this job, start sampling.
3. **Power & flash:** 3.3 V on → **1.0 s settle** → detect the chip with
   openocd (`adapter serial <probe_serial>`), verify it against the registry
   `dut` → flash and verify, with the recipe of the target (below). Order is mandatory: SWD
   without power, or too early after power-on, fails with misleading errors
   (the DUT has no other supply). Each openocd call gets the budget
   `min(60 s, remaining timeout_s)`; running out names the step ("timeout_s=60
   exhausted during flash, attempt 2/3"). Step durations go into `meta.toml`
   (`setup_s`).
4. **Wait for start** until `timeout_s` is used up. Lines received before the
   flash belong to the old image and are only logged; a banner counts only if
   its `boot` line arrived after the flash began. The banner is validated on
   each fresh `spec`: `chip` against the registry `dut`, `sys_clk` against the
   nominal clock of that DUT (150 MHz RP2350, 125 MHz RP2040; STM32 clocks are
   the firmware's choice and are not checked), `config`
   against the manifest `config_id`, every signal in `signals=` against the
   registry `logic_map`, an `err` record or an old-format spec line fails at
   once. The manifest is a *claim* by the submitter; the banner is the flashed
   firmware's *self-description* — both must agree, which turns three silent
   errors loud (wrong .elf, stale firmware, wiring drift). Event rules
   (`end` before `start`, `start` before `spec`, duplicates, look-alikes):
   `INTERFACE.md` §3.1. No start in time → the job fails ("no measurement start
   within timeout_s=…"), the UART log is kept.
5. **Measure:** the start event is mapped to a sample index (time base below);
   samples before it are discarded, from it on the span streams to the trace
   files. `results/.measuring` (rigd's watchdog marker; rigd removes it when the
   job leaves `running/`) and a provisional `meta.toml` are written. The
   span ends at the earliest of: `!rig,end`; the sample count reaching
   `max_duration_s · 100 kS/s` (sample-exact — counting samples, never
   wall-clock time); a wall-clock backstop `max_duration_s + 2 s`
   (`ended_by_wall_clock = true`: the stream lost samples; `rigctl check`
   fails such a job). A meter that
   delivers nothing for 1 s, or whose fetch thread died, is an error.
6. **Drain and post:** keep pumping until the trace holds the end index (at
   most 1 s, else clamp and record it), truncate there, read the UART 0.3 s
   longer (phase `post`), stop sampling.
7. **Cleanup, unconditionally and in this order:** stop the meter and close
   it (PPK2 output off, port closed), then join the UART reader and close its
   port -- the DUT is off before the join can wait -- all before any slow
   I/O; finalize the trace headers; close `uart.csv`; then the analysis
   (streamed over the memory-mapped trace in blocks of 10⁷ samples; width
   medians exact, energy medians exact up to 10⁷ pulses per signal, beyond
   that from a log histogram and flagged `e_high_median_approx = yes`) and the
   final `meta.toml`, written atomically. Each step runs on
   its own; the first exception is the job's error, later ones are listed as
   `cleanup_errors`. SIGTERM/SIGINT only set a cancel flag that `pump()` turns
   into a clean stop at a safe point; during cleanup both are ignored, so a
   second signal cannot cut the power-off or the meta write.

**Flash recipes (step 3).** Every call starts with `-f <openocd_interface>
-c "adapter serial <probe_serial>"`; `rig/flash.py` builds the rest. RP rigs
detect over `rp2350` first, then `rp2040`; an STM32 rig tries only its own
target. The `rp2350` recipe (used by both architectures, and as the first
detect attempt on RP2040 rigs) and the STM32 recipes have not run on hardware;
for the RP2350 the checks are §9 item 7.

| `dut` | detect | program |
|---|---|---|
| `rp2040` | `init; reset halt; shutdown` | `program {<elf>} verify reset exit` |
| `rp2350` | `init`, select the active core, `reset halt`, halt guard, `echo "rig-active-core [target current]"`, `shutdown` | `init`, select, `program {<elf>} verify`, `poll off`, `if {[catch {reset run} e]} {echo "rig-reset-unconfirmed $e"}`, `shutdown` |
| `stm32f4x`, `stm32f7x` | `init; reset halt; shutdown` | `program {<elf>} verify reset exit` |

* **RP2350, one config for both architectures.** `USE_CORE` puts cm0/cm1 and
  rv0/rv1 into both core slots and openocd examines whichever is active. The
  ELF's architecture does not change the recipe. It needs Raspberry Pi's
  openocd fork. That cfg leaves `rp2350.cm0` selected, so both steps first run
  `if {[rp2350.rv0 was_examined]} {targets rp2350.rv0}`; without it, `program`
  finds no flash bank while RISC-V is active.
* **RP2350 halt guard.** `reset halt` silently skips cores that are not there, so
  exit code 0 alone proves no halt. Detect therefore runs
  `if {[[target current] curstate] ne {halted}} {echo "rig-not-halted [target current]"; shutdown error}`.
  The marker becomes its own error (the RP2350 answered but a core did not
  halt), and `rp2040` is not tried after it.
* **RP2350 final reset.** It is wrapped in `catch`: after a flash of the other
  architecture the bootrom switches and reboots within about 1 ms, while
  openocd is still resetting, so the reset can report an error although the
  new image boots. The caught error is echoed as `rig-reset-unconfirmed <error>`:
  `flash.py` warns on it and still exits 0, while rig-run relies on the banner,
  which a reset that really failed leaves missing.
* **STM32 examine-end override.**
  `stm32f4x.cpu configure -event examine-end { mmw 0xE0042004 0 0x7; mmw 0xE0042008 0x1800 0 }`
  (F7: `stm32f7x.cpu`) replaces the stock handler, whose DBGMCU bits keep the clocks running in Sleep, Stop and
  Standby and would skew the measurement. It clears those bits and keeps the
  watchdog freeze. No `adapter speed` and no `reset_config` are set.
* **Chip identification.** The core name in openocd's `processor detected`
  line names the chip. `stm32f4x.cfg` also connects to an F7 and the reverse,
  so an STM32 rig requires that line, and another family fails the chip check.
  RP targets need no line (a RISC-V core prints none); the SWD DP version
  separates RP2040 from RP2350.

**`start = "boot"`:** steps 1–3 as above, then a **pre-check**: the banner of
the unmeasured post-flash run must arrive and validate within `timeout_s` (a
wrong, silent or crashing image fails here without spending
`max_duration_s`). Then power off, 0.2 s pause, power on: the span starts at
the sample mapped from power-on, so the cold boot is measured. The measured
boot's banner must validate within 5 s (by the spec line's stamp, not when it
was read), `!rig,start` is ignored, `!rig,end`
ends the span.

**Time base.** The PPK2 samples at a fixed 100 kS/s without per-sample host
time stamps. Every raw read k gives the cumulative sample count `N_k` and its
monotonic stamp `t_k`; since every sample was acquired before it was read,
`t_k − N_k · 10 µs` bounds the stream's start offset from above. The offset
for an event is the minimum of these bounds over reads within ±2 s of it; the
event's sample is `(t_event − transmission time of the line − offset) / 10 µs`.
A cut whose sample has not arrived yet is pending until it has. Expected error
of a UART cut: a few ms (probe CDC latency late, minimal PPK2 read latency
early, read granularity, drift ≤ 0.2 ms) — to be confirmed on hardware by the
selftest (`sync_start_error_ms = 50 − t_first_rise_ms`, `sync_end_error_ms =
(duration_ms − t_last_fall_ms) − 50`, positive = cut late, tolerance ±20 ms). The
`max_duration_s` end and all signal edges inside the span are sample-exact.
`stream_gap_ms` (offset at the time of the end cut minus offset at the start,
signed) shows
lost samples; `rigctl check` fails a job when `|stream_gap_ms|` exceeds
`max(20 ms, 100 ppm · duration)`. Details: `INTERFACE.md` §6.

## 7. Multi-user model

Two groups with distinct jobs, so submitters can never touch hardware:

- **`rig`** (device access): the `rigd` system user and leo only. udev grants
  `GROUP="rig", MODE="0660"` on both devices.
- **`rigusers`** (queue access): all submitters plus `rigd`. Spool dirs
  (`queue/ running/ done/ failed/`) are `2770 root:rigusers` — setgid
  inherits the group; `rigctl submit` enforces `g+rwX` on bundles.
  `staging/<user>/` is `0700`, the user's alone.

Deliberate decision: this is a **group-trust model**. Technically a
`rigusers` member could rename someone else's queued job or edit a
`job.toml`; `rigctl cancel` checks the submitter only advisorily. For a lab
with a handful of known students this is appropriate; real enforcement
(accounting, quotas, untouchable foreign jobs) is exactly what the Slurm
migration brings. Hardening it now would mean rebuilding Slurm features by
hand.

## 8. Testing

Three tiers; only one needs hardware:

1. **Unit (pytest, runs on any host + CI):** manifest validation (new keys,
   rejected old keys, bounds), claim semantics (real renames in a tmpdir),
   registry parsing, the UART protocol table (control words exact, look-alikes
   inert), per-line reader stamps, the PPK2 fetch path (empty reads never
   decoded, a dead fetch thread raises), the offset estimator with synthetic
   latency of both signs, pending cuts under delivery lag, trace header rewrite
   and readability after a simulated kill, and the streaming channel analysis
   against an in-memory reference on pulses that straddle block borders.
2. **Fake-backend end-to-end (no hardware):** the device layer (`rig/devices.py`,
   `rig/ppk2.py`) sits behind an interface; the fake meter has a sample clock
   driven by monotonic time and delivers in blocks with a lag behind the UART,
   so cuts are pending as on hardware. The *complete* chain — `rigctl submit`
   → `rigd` claims → `rig-run` → `done/` with `channels.csv` — runs as a CI
   integration test, for both end paths and every fake mode (`RIG_FAKE_MODE`:
   no start, early start, end first, duplicate start, look-alikes, stale image,
   partial lines, reboot, bad/old spec, silent boot, hardware failure, meter
   stall, UART failure, hang, …), including watchdog stages, SIGTERM in each
   state, the cleanup order, and rig free and unpowered after every end.
3. **Hardware selftest as sentinel:** the `rig_selftest` firmware is the
   canonical reference job: `!rig,start`, 50 ms, 20 frames of 100 ms in which
   all eight signals rise together and `signal n` falls after (n+1) ms, 50 ms,
   `!rig,end`. `rigctl selftest <rig> --runs N` submits N such jobs pinned to
   the rig and checks each (20 complete pulses per signal, widths within
   ±max(1 %, 20 µs), common rise within 10 µs, signed UART-cut errors within
   ±20 ms, `end_reason = "end"`, no clamp, stream gap in tolerance) and the
   spread of the signal 7 frame energy across the jobs (≤
   `selftest_spread_pct`, default 0.5 %), plus the registry band
   `selftest_e_frame_uJ` once one is set. The band applies to Arm runs only: a
   run with a RISC-V ELF prints its median frame energy and skips the band,
   because the rig's band is an Arm number; the spread check applies to both.
   `--arch riscv` picks `rig_selftest-<dut>-riscv.elf` instead of
   `rig_selftest-<dut>.elf`. `--dry-run` submits nothing; it checks the ELF, a
   selftest bundle against the registry, the detect and program argv, and runs
   openocd on the configs only, up to but not including `init`. Acceptance test after every
   rewiring (`wiring` bump) and drift watchdog in one. The bands of the
   previous selftest firmware (per-step energies, measured 2026-09-06 and
   2026-09-15) do not carry over and are in the git history; each rig gets its
   new band from its first selftests.

## 9. Open items

1. `adapter serial` selection with the probe: **untested** (precondition for
   multi-rig; only one probe was ever on the bus).
2. Exclusive serial access across process boundaries — **resolved
   2026-09-06**: with a selftest running through the daemon, `smoke_ppk2.py`
   was refused by the PPK2 port ("Could not exclusively lock port"). The
   probe UART was *not* opened exclusively: `uart_collect.py` read the job's
   lines and the job died with "multiple access on port?". `SerialUart` and
   `uart_collect.py` now open with `exclusive=True` (3aebf1e); retest: both
   tools refused, job PASSED.
3. Two probe serials observed 2026-09-01 — **resolved 2026-09-02**: two
   physical probes exist, one per DUT. `E6647C740353882E` was used with the
   Pico 1 (RP2040), `E664A836A367AF37` with the Pico 2 (RP2350; attached).
   Label both physically; each registry entry pins its rig's probe serial.
   Since 2026-09-15 the registry has four rigs in connection order (§3);
   `E6647C740353882E` is rig-a, the Pico (RP2040).
4. Probe firmware 1.0.1: openocd reports a "low-performance workaround" —
   update is a nice-to-have.
5. Mail delivery path from the workstation — **sidestepped 2026-09-06**:
   notifications go through Telegram (`deploy/rig-telegram`); `rig-mail`
   stays as the alternative if a relay ever becomes available.
6. Hardware checks after v0.5.0 (spec §12): measured UART-cut accuracy on
   RP2040 and RP2350 (into `INTERFACE.md`, `SYNC_TOL_MS` adjusted if needed);
   own PPK2 fetch thread over ≥ 1 h (CPU load, `stream_gap_ms`); boot mode
   (power cycle boots the new image, inrush visible); selftest bands and
   spread per rig; a long span (disk throughput, analysis time vs.
   `POST_FACTOR`); SIGTERM cancel leaves the PPK2 clean; installer upgrade on
   the workstation.
7. Hardware checks for RP2350 RISC-V and the shared RP2350 recipe, none done
   yet (STM32 is not part of them, no rig is wired):
   - `rig-active-core` reads `rp2350.cm0` with an Arm image and `rp2350.rv0`
     with a RISC-V image, and no `rig-not-halted` appears.
   - On rig-b and rig-d, an Arm, then a RISC-V, then an Arm selftest job: the
     right active core is logged, the old image is halted (no banner between
     detect and program), program verifies, and the new image boots in both
     directions. If this fails, the fallback is one cfg per architecture
     (`rp2350.cfg`, then `rp2350-riscv.cfg`, each with its own halt guard).
   - The architecture switch works, i.e. OTP
     `BOOT_FLAGS0.DISABLE_AUTO_SWITCH_ARCH` and secure boot are unset.
   - On the RP2040 rigs the `rp2350` attempt with four cores still fails
     cleanly, `rp2040` is detected and `setup_s.detect` is comparable.
   - `rigctl selftest <rig> --arch riscv --runs 5` passes on rig-b and rig-d;
     record the median frame energy.
   - openocd's examine lines match the parser (`Cortex-M33 r1p0 processor
     detected`, `Examined RISC-V core`).
   - `rigctl selftest <rig> --dry-run` passes on the workstation for all four
     rigs.

## 10. Out of scope

- The firmware under test (built by the submitters against `INTERFACE.md`).
- A host→DUT command channel; several spans per job; re-analysing results of
  versions before v0.5.0.
- Web dashboard / HTTP API — terminal via `rigctl` (later `squeue`) suffices.
- Heartbeat timer — systemd `OnFailure` covers the realistic daemon-death case.
- Hardening against malicious submitters (see §7).

## Appendix A — Slurm migration

When the group's Slurm rollout lands: `rigd` + `rigctl` retire. Per node
`GresTypes=rig`, typed `rig:rp2350`; an `sbatch` wrapper calls the same
`rig-run`; the rig-id comes from a prolog mapping (allocated GRES index →
registry). Registry, udev rules, `rig-run`, bundle format, result layout, and
the selftest stay unchanged. Preconditions before migration starts: open
items 1 + 2 resolved, plus half a day for a single-node GRES prototype.
Deliberately nothing more — design notes for infrastructure that does not
exist yet rot faster than they help.
