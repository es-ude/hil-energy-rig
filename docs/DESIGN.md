# odt-rig — Measurement Job Spooler Design

Status: **approved** (design review Leo + Claude, 2026-09-02).
Scope: host-side orchestration for the HIL energy/latency rig(s) on the lab
workstation. The benchmark firmware is es-ude/OnDeviceTraining#419 and out of
scope here. Empirical contracts below are sourced from the 2026-09-02
discovery report (see `logs/` in this repo).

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

Three entry points in this uv project (repo adopted from the 2026-09-01 rig
bring-up; `measure.py` + `rig/` are refactored into the executor):

| Entry point | Role |
|---|---|
| `rigd` | daemon (systemd, dedicated user): consumes the queue, allocates rigs, watchdog, health, notifications |
| `rigctl` | CLI on the workstation: `submit` / `list` / `status` / `cancel` / `selftest` |
| `rig-run` | executor: (rig-id, job-dir) → measurement → results written into the job-dir |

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
```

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
  while other rigs keep working.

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
`cancel.request` file into the job dir, `rigd` sees it on its next tick,
kills the process group, PPK2 output off, → `failed/`. Submitters never
signal `rigd`'s processes directly.

Job-ID: `YYYYMMDD-HHMMSS-<user>-<4hex>` — sortable, so FIFO comes for free.

**Retention:** job directories in `done/` and `failed/` are kept; only the
raw traces (`results/trace_<n>.npz`, the one thing that grows — some hundred
MB per day at 100 kS/s) are deleted by `rigd`'s health sweep once older than
`trace_retention_days` (rigd.toml, default 30, 0 = keep forever). Submitters
who need the raw evidence rsync it out within that window. `energy.csv`,
`meta.toml`, `uart.csv` and `run.log` stay, so every job remains auditable.

Two files with distinct authorship in every bundle:

```toml
# manifest.toml — written by the SUBMITTER
[firmware]
elf       = "firmware.elf"
git_sha   = "…"               # provenance, mandatory
config_id = "har_float32"

[rig]
dut = "rp2350"                # matching requirement
# rig_id = "rig-b"            # optional: pin a specific rig (rig-b = Pico 2)

[measurement]
n_steps   = 100
repeats   = 10
timeout_s = 600               # hard watchdog for this job
# seconds_per_repeat = 3.0    # optional, default 3.0: capture length per repeat
# note: the PPK2 sample rate is fixed (100 kS/s) and therefore not a job
# parameter; the effective rate is recorded in results/meta.toml
```

```toml
# job.toml — written by the SYSTEM (rigctl/rigd)
job_id = "20260902-141503-leo-a3f1"
submitter = "leo"
submitted = "…"   started = "…"   finished = "…"
rig_id = "rig-b"
wiring = 1                    # stamped from the registry
rigd_version = "0.1.0"
```

`rigctl submit` validates (mandatory manifest fields, `.elf` present and a
plain filename, `dut` known in the registry, a pinned `rig_id` present in
the registry with that same `dut`, no symlinks, none of the system-written
names `results/ job.toml error.txt cancel.request` present, sane upper
bounds on `repeats`/`timeout_s`), changes the bundle's group to the queue's
group and enforces `g+rwX` on it (files made under the user's `0700`
staging dir carry the user's primary group, which `rigd` is not in),
assigns the job-id, and **renames atomically** from staging into `queue/` —
a half-uploaded bundle can never be claimed because `rigd` never looks at
`staging/`; `submit` is the user's explicit "upload complete".

Results, written by `rig-run` into the job dir:

```
results/
  channels.csv     # core, always: per repeat × channel D0..D7 + total; schema=1 (v0.3.0)
  energy.csv       # profile train_steps: per repeat × phase + aggregate; schema=2 (+cyc, 2026-09-06)
  uart.csv         # raw UART lines
  trace_<n>.npz    # per repeat: current samples + digital bits (raw evidence;
                   # deleted by rigd after trace_retention_days, default 30)
  meta.toml        # detected chip, serials used, sys_clk, ppk2-api version,
                   # wiring, timestamps
  run.log
```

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
- **Watchdog:** manifest `timeout_s` is hard: kill the process group → PPK2
  output off → `failed/` + `error.txt`. The PPK2-off step runs as a `finally`
  after *every* job end, however it ended — the DUT is guaranteed unpowered
  between jobs.
- **Crash recovery at startup:** anything still in `running/` is by
  definition dead → PPK2 outputs of the affected rigs off, job → `failed/`
  ("rigd restart during run"). Measurement runs are not resumable by design —
  partial repeats would be scientifically worthless; resubmitting costs one
  command.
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

Since v0.3.0 `rig-run` is a neutral capture core plus an analysis profile
chosen by the manifest (`train_steps` default, `none`); steps 1-5 and 7-8
are the core, step 6 is `train_steps` running on the stored traces after
power-off. Details, `channels.csv` and the profile interface:
`docs/superpowers/specs/2026-09-24-neutral-core-profiles-design.md`. The
checks in step 4 split accordingly: chip, clock, config and wiring of every
named channel are core; `steps_per_window`/`batch` belong to `train_steps`;
the D0 guard in step 5 waits on the profile's trigger channel (the lowest
named channel otherwise, none for a pure power capture).

Invocation: `rig-run --rig <rig-id> <job-dir>` (rig-id alternatively via
environment — exactly the later Slurm prolog interface). Reads registry +
manifest, writes `results/` into the job dir, exit code is the verdict. It
knows nothing about queue or spool and stays hand-invocable (the smoke-test
path).

1. **Resolve** devices at runtime via VID/PID + serial + interface number.
   Open the PPK2: **stop + drain first** (it keeps streaming after killed
   jobs; a stale stream kills the next session with a decode error).
2. **Preflight:** probe serial and PPK2 present; PPK2 output off as the
   defined starting state.
3. **Power & flash:** 3.3 V on → **1.0 s settle** → openocd with
   `adapter serial <probe_serial>` and the target cfg for the registry `dut`;
   verify the detected chip against the registry (mismatch = abort). Order is
   mandatory: SWD without power, or too early after power-on, fails with
   misleading errors (the DUT has no other supply).
4. **UART sync:** actively drain the boot banner (`reset_input_buffer()` is
   not enough — the CDC bridge buffers across jobs), then parse the
   firmware's `boot`/`spec` lines and check: `steps_per_window` against the
   manifest `n_steps`; `chip` against the registry `dut`; `sys_clk` against
   the nominal clock of that DUT (150 MHz RP2350, 125 MHz RP2040); every
   marker channel the firmware names against the registry `logic_map`
   (wired channels). The manifest is a *claim* by the submitter; the `spec`
   header is the flashed firmware's *self-description* — both must agree,
   which turns three silent errors loud (wrong .elf, stale firmware,
   marker-map drift).
5. **Measure:** start sampling, discard the warm-up window (first samples
   after power-on are unusable), then collect `repeats` captures. One repeat is
   one fixed-duration capture of `seconds_per_repeat` (manifest, default 3.0 s)
   that contains several marker windows; the per-phase energies of those windows
   are medianed *per repeat*, and the repeats are what `results/energy.csv`
   lists. The capture is bounded by **counting samples, not wall-clock time**
   (the 96.7 % yield bug lives here, permanently buried). **D0 guard:** the
   firmware announces its marker rate; if D0 shows no edges within one
   repeat (`seconds_per_repeat`, checked in 1 s slices; #18: a window
   longer than the first slice is legitimate, one longer than a repeat could
   never yield 3 windows)
   (constant 0 *or* 1) → abort with "check logic-port VCC" — a missing
   logic VCC otherwise yields plausible
   energy values with no phase attribution and no error.
6. **Integrate** energy per phase between marker edges (D0 window, D1–D3
   phases); cross-validate against the UART `win` cycle counts (observed
   agreement 0.006 %) — the deviation is carried as a column and flagged
   above a warning threshold.
7. **Write** `results/` (§4), including full provenance in `meta.toml`.
8. **Finally, unconditionally:** stop + drain sampling, PPK2 output off,
   close UART — on success, exception, timeout kill, or Ctrl-C alike.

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

1. **Unit (pytest, runs on any host + CI):** manifest validation, claim
   semantics (real renames in a tmpdir), registry parsing, UART parser vs.
   garbage lines — and above all the **integration math against synthetic
   golden traces**: constructed current arrays + digital bits with exactly
   known per-phase energy, including edge cases (edge exactly on a sample
   boundary, discarded warm-up window, missing samples). Each golden test is
   held once against a deliberately broken integration (mutation check).
2. **Fake-rig end-to-end (no hardware):** the device layer (`rig/devices.py`,
   `rig/ppk2.py`) sits behind an interface; a `FakeRig` delivers
   deterministic traces. The *complete* chain — `rigctl submit` → `rigd`
   claims → `rig-run` → `done/` with `energy.csv` — runs as a CI integration
   test, including failure paths (timeout kill, health fail → notify hook
   fired).
3. **Hardware selftest as sentinel:** the `rig_selftest` firmware is the
   canonical reference job: known phase durations (2000/2500/500 µs), known
   energy bands. `rigctl selftest rig-a` checks a rig against these bands —
   acceptance test after every rewiring (`wiring` bump) and drift watchdog
   in one. Measured on the Pico 2 (rig-a at the time, rig-b since 2026-09-15)
   through the daemon (2026-09-06, three runs of
   10 repeats): phases exactly 2000.0/2500.0/500.0 µs, 10 intervals per
   window, UART cross-check +0.004 %, E_step medians 309.8 / 310.6 / 310.6 µJ
   with 0.045 / 0.037 / 0.021 % spread within a run (first run after
   power-up reads ~0.25 % low). `SPREAD_TOL_PCT` is 0.1 %, the registry band
   for that board `[305, 315]` µJ (±1.5 % around 310; 2026-09-01 hand runs gave
   308.0 and 310.9). Every rig gets its own band from its first selftest.
   The Pico (RP2040, rig-a) spreads 0.18–0.20 % between repeats with no
   warm-up trend (2026-09-15, four runs of 10 repeats), so its entry sets
   `selftest_spread_pct = 0.5`; the code default stays 0.1 %.
   With the selftest firmware's per-iteration deadline (2026-09-15, needed so
   the RP2040 keeps 2000/2500/500 µs) the Pico 2 measures 297–298 µJ per step
   instead of 307–310, so rig-b's band is `[293, 303]` µJ.
   RP2040 boards read about 1.5–1.7 % low on their first run after power-up
   (rig-c 2026-09-15: 405.9 µJ cold, then 412.8 and 411.3 µJ), so their
   bands span −2.5 % / +2 % around the warm median; the Pico 2 dips ~0.25 %.
   Bands after the rebuild (2026-09-15): rig-a 404–422, rig-b 293–303,
   rig-c 402–420, rig-d 300–311 µJ; the Pico 2 W reads 2.7 % above the Pico 2.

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
6. Final `energy.csv` column layout — **pinned 2026-09-06** as schema 2
   (spec docs/superpowers/specs/2026-09-06-benchmark-firmware-design.md §6.2).

## 10. Out of scope

- The #419 benchmark firmware (lives in es-ude/OnDeviceTraining).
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
