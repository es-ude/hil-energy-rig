# hil-energy-rig

Hardware-in-the-loop rig for energy and latency measurements on microcontrollers
(Raspberry Pi Pico / Pico 2, each also as the W variant). The firmware on the DUT
drives up to eight signals (`signal 0` .. `signal 7`) and starts and ends
the measurement over UART; the rig measures the current (PPK2, 100 kS/s) and the
signals and reports pulse duration, energy and current per signal.

This repository contains the host side (spooler `rigd`, CLI `rigctl`,
executor `rig-run`, client `rig-remote`), the firmware library `rig_marker`
and a selftest firmware. The firmware under test is built by whoever measures; it
is NOT included here.

## Contents

0. [Repository layout](#repository-layout) -- where to find what

**Part A -- For users (who measure)**

1. [What the rig measures](#what-the-rig-measures)
2. [The rigs](#the-rigs)
3. [Installing the client](#installing-the-client)
4. [Connecting firmware: rig_marker](#connecting-firmware-rig_marker)
5. [Submitting a job](#submitting-a-job)
6. [Job lifecycle](#job-lifecycle)
7. [Results and checks](#results-and-checks)
8. [Rules for reliable measurements](#rules-for-reliable-measurements)

**Part B -- Measurement results of the rig (what users should know)**

9. [Accuracy and spread (v0.5.0, 2026-10-10)](#accuracy-and-spread-v050-2026-10-10)
10. [Differences between the boards](#differences-between-the-boards)
11. [Findings from commissioning (2026-09)](#findings-from-commissioning-2026-09)

**Part C -- For server admins**

12. [Installation, upgrade, versions](#installation-upgrade-versions)
13. [Registry and selftest](#registry-and-selftest)
14. [Operations: storage, notifications, clock](#operations-storage-notifications-clock)
15. [Toolchain on this host](#toolchain-on-this-host)
16. [Development: scripts, tests, firmware, release](#development-scripts-tests-firmware-release)

Further documents:

| Document | For whom | Content |
|---|---|---|
| `INTERFACE.md` | Users | Firmware <-> rig interface: signals, UART protocol, manifest, time base and accuracy |
| `client/README.md` | Users | `rig-remote`: submit and fetch jobs from your own machine |
| `WIRING.md` | Admins | Wiring of a rig, commissioning order |
| `deploy/INSTALL.md` | Admins | Installation, upgrade, notifications, selftest |
| `docs/DESIGN.md` | Developers | Structure of spooler, executor and spool |
| `examples/README.md` | Users, admins | Benchmark template `bench_crc32` with measured results; test firmwares for cancellation, long spans and start timeout |

## Repository layout

Which part you need depends on who you are:

* **You measure firmware:** `client/` (submit from your machine),
  `firmware/rig_marker/` (link it into your firmware), `examples/` (a
  benchmark to copy), `INTERFACE.md` (the contract). You never need to read
  `rig/`.
* **You run the workstation:** `deploy/`, `udev/`, `WIRING.md`, Part C below.
* **You change the host software:** `rig/`, `tests/`, `docs/DESIGN.md`.

```
client/            rig-remote: bash client for submitters (ssh + rsync only)
firmware/
  rig_marker/      C library the DUT firmware links: signals, !rig,start/!rig,end
  rig_selftest.c   reference firmware for `rigctl selftest`
examples/          bench_crc32 benchmark template, test firmwares, prebuilt .elf in bin/
rig/               the host software (Python package, map below)
tests/             pytest suite; runs without hardware (fake backend)
deploy/            installer, systemd units, notify hooks, config templates
udev/              device permissions for the PPK2 and the Debug Probe
docs/              DESIGN.md (architecture); superpowers/ holds specs and plans
smoke_ppk2.py, flash.py, uart_collect.py, drift.py
                   hand tools for commissioning a rig (WIRING.md §7)
logs/              output of the hand tools
```

### The host software: `rig/`

Four programs (entry points in `pyproject.toml`) sit on shared modules. A job
travels left to right through them:

    rigctl submit ──> spool queue/ ──> rigd claims ──> rig-run measures ──> done/ | failed/
       ctl.py           spool.py        daemon.py          run.py               check.py

| Layer | Modules | What they do |
|---|---|---|
| Programs | `ctl.py` (`rigctl`), `daemon.py` (`rigd`), `run.py` (`rig-run`), `analyze.py` (`rig-analyze`) | CLI, queue daemon, executor of one job, re-analysis of a stored trace |
| Queue and config | `spool.py`, `manifest.py`, `registry.py`, `config.py`, `notify.py`, `version.py` | Spool directories (the directory a job sits in *is* its state), bundle validation, `rigs.toml`, `rigd.toml`, notify hook, `rigctl version` |
| One measurement | `session.py`, `sync.py`, `uart.py`, `trace.py` | State machine of a run (no I/O, fully testable), UART-time-to-sample mapping, UART protocol and reader, trace files on disk |
| Results | `channels.py`, `signals.py`, `results.py`, `check.py`, `selftest.py` | `channels.csv` analysis, sample constants, `meta.toml`/`uart.csv` writers, `rigctl check` verdict, selftest judgement |
| Hardware | `backends.py`, `hw.py`, `ppk2.py`, `flash.py`, `devices.py` | Backend interface; real backend: PPK2 with its own fetch thread, openocd flashing, USB discovery by VID/PID + serial |
| Targets | `targets.py`, `elf.py` | Per-dut flash facts (openocd cfg, recipe, cores, ELF architectures); the architecture an ELF was built for, checked against its dut |
| No hardware | `fake.py`, `synth.py` | Fake backend (a simulated rig on the real clock) and the selftest pattern as a synthetic trace; used by the tests |
| Misc | `logging_setup.py` | Console + file logging for the hand tools |

Good starting points: the module docstrings (every file opens with what it is
for; "spec §n" refers to `docs/DESIGN.md` or the newest spec under
`docs/superpowers/specs/`), `rig/run.py` for the course
of one measurement, `rig/session.py` for the start/end rules, and
`tests/test_e2e_fake.py` for the whole chain running without hardware. The
reasoning behind the structure is in `docs/DESIGN.md`.

---

# Part A -- For users

## What the rig measures

    PC --USB-- Debug Probe --SWD+UART-- Pico <--3V3(Pin 36)-- PPK2 --USB-- PC

* **Current** on the Pico's 3V3 rail, 100 kS/s (one sample every 10 us),
  supplied by the PPK2. The Pico's USB socket stays empty.
* **Eight signals** `signal 0` .. `signal 7` (GP2..GP9 to D0..D7 of the PPK2),
  sample-accurate relative to the current.
* **UART** of the firmware via the Debug Probe: banner, control lines
  `!rig,start` / `!rig,end`, the firmware's own output.

From this the rig computes, per signal, the pulse duration, the energy per pulse, totals,
current and duty cycle, and for the whole span energy, duration and mean
current. Energy is always attributed to work via the signals --
see [Rules](#rules-for-reliable-measurements).

## The rigs

| `rig_id` | Board | `dut` | Notes |
|---|---|---|---|
| `rig-a` | Pico | `rp2040` | |
| `rig-b` | Pico 2 | `rp2350` | |
| `rig-c` | Pico W | `rp2040` | CYW43 radio chip on the same 3V3 rail, draws measurably more |
| `rig-d` | Pico 2 W | `rp2350` | CYW43 radio chip on the same 3V3 rail, draws measurably more |

The bench has `dut` `rp2040` and `rp2350`; the W boards share the `dut` with
their base board. **A job without `rig_id` lands on the first free rig
with a matching `dut` -- so sometimes on the W board, sometimes on the base board.** The
boards differ by 1 to 3 % in energy
([measurements](#differences-between-the-boards)), and `meta.toml` only names
`rig_id`, `dut` and serial numbers, not the board. For comparable
measurement series, therefore always pin `rig_id` in the manifest.

The authoritative mapping is in `/srv/rig/registry/rigs.toml`.

**Arm and RISC-V.** The RP2350 rigs (`rig-b`, `rig-d`) take Arm Cortex-M33 and
Hazard3 RISC-V firmware with the same manifest (`dut = "rp2350"`); the
architecture follows the ELF and `meta.toml` records it as `arch`
(`INTERFACE.md` §5). RISC-V has not been tested on a rig yet, and all measured
numbers in this document are Arm.

**STM32 is prepared, not usable.** `stm32f4x` and `stm32f7x` exist as `dut`
with flash recipes, registry keys and a wiring checklist (`WIRING.md` §8), all
untested on hardware. No STM32 rig is wired, and `rigd` cannot run STM32 jobs
yet.

## Installing the client

`rig-remote` is a single bash script; nothing is built or installed with a
package manager. You need an SSH account on the workstation (from a rig
admin), the uni network or VPN, and `ssh` + `rsync` on your Linux or macOS
machine.

```sh
git clone git@github.com:es-ude/hil-energy-rig.git
cd hil-energy-rig
mkdir -p ~/.local/bin
ln -sfn "$PWD/client/rig-remote" ~/.local/bin/rig-remote    # ~/.local/bin must be on PATH

mkdir -p ~/.config/hil-energy-rig
cp client/rig.env.example ~/.config/hil-energy-rig/rig.env  # then set RIG_HOST and RIG_USER

rig-remote doctor                                           # ssh, staging and rigctl should say ok
```

* **Update:** `rig-remote update` (a fast-forward `git pull` of the clone); the link picks up the new script.
* **Moved the clone?** The link still points to the old place
  (`rig-remote: command not found` or "no such file"). Re-run the `ln -sfn`
  line from the new directory.
* **Uninstall:** `rm ~/.local/bin/rig-remote ~/.config/hil-energy-rig/rig.env`.

Details on the env file, every command and troubleshooting: `client/README.md`.

## Connecting firmware: rig_marker

`firmware/rig_marker/` is the library a firmware uses to attach to the rig
(`INTERFACE.md` §4). It drives `signal 0` .. `signal 7` (GPIO
`pin_d0` .. `pin_d0+7`, default GP2; only the bits in `cfg.signals`), sends
`boot`/`spec` and the control lines.

    rig_config_t cfg = { .name = "my_benchmark", .config_id = "my_benchmark",
                         .sys_clk_khz = 150000, .pin_d0 = 2, .signals = 0x01 };
    rig_init(&cfg);
    rig_measure_start();                          // sends !rig,start
    rig_signal_set(0, 1); work(); rig_signal_set(0, 0);
    rig_measure_end();                            // sends !rig,end

Include it via CMake FetchContent with a pinned release tag (`v<version>`).
The selftest firmware uses the same library, so `rigctl selftest`
validates it on every run. A host backend (`cc`, stdout) for tests
without hardware: `tests/test_rig_marker_host.py`.

A complete benchmark to start from: `examples/bench_crc32.c` compares two
implementations in one job, each framed by its own signal, with an idle
window as the baseline; `examples/bench_crc32_report.py` turns its
`channels.csv` into time and energy per call (`examples/README.md`).

## Submitting a job

A bundle is a directory with `manifest.toml` and the `.elf`
(complete in `INTERFACE.md` §5):

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "…"
config_id = "my_benchmark"          # must match the spec line

[rig]
dut    = "rp2350"
rig_id = "rig-b"                    # recommended, see "The rigs"

[measurement]
max_duration_s = 120     # required, number in [0.00001, 14400]; upper limit from measurement start
timeout_s      = 60      # required, integer in (0, 3600]; from start until measurement start
# start        = "uart"  # optional: "uart" (default) | "boot"
```

Keys from earlier versions (`repeats`, `seconds_per_repeat`, `profile`,
`n_steps`) and unknown keys in `[measurement]` are rejected.

**From your own machine** (recommended): `rig-remote run <bundle>` uploads,
enqueues, waits, checks and fetches the results -- setup in
`client/README.md`.

**On the workstation:** place the bundle under `/srv/rig/spool/staging/$USER/<name>/`,
then

    rigctl submit <bundle>        # prints the job ID
    rigctl list                   # all jobs with state and rig
    rigctl status <job-id>
    rigctl cancel <job-id>        # cancel your own job, waiting or running
    rigctl check <job-id>         # plausibility check of a finished job

## Job lifecycle

1. `rigd` reserves the pinned `rig_id` or the first free, healthy rig
   with a matching `dut` and starts `rig-run`.
2. `rig-run` switches on the supply, detects the chip and flashes; the
   firmware boots, sends `boot`/`spec` and then `!rig,start` -- from here on
   it is measured.
3. The measurement ends with `!rig,end` or after `max_duration_s`
   (sample-accurate), whichever comes first. `timeout_s` limits everything
   before that (supply, flashing, booting, waiting for `start`); if no
   `start` arrives by then, the job fails.
4. Results are written, the DUT is unpowered, the rig is free -- on
   every path, including errors, cancellation and watchdog.

With `start = "boot"` the measurement instead begins at power-on after
flashing; the boot process is part of the span, `!rig,start` is ignored and
`!rig,end` ends the measurement (`INTERFACE.md` §5).

## Results and checks

Results are under `/srv/rig/spool/done/<job-id>/results/` (failed
jobs under `failed/`, with everything that had been written up to that point):

| File | Content |
|---|---|
| `channels.csv` | Schema 2: per `signal 0` .. `signal 7` edges, complete high pulses, median duration and energy per pulse, totals, current, duty cycle, first/last edge; row `total` with energy, duration and mean current of the span |
| `uart.csv` | every UART line with receive time: `phase,t,line,event` (`preflash`, `pre`, `measure`, `post`) |
| `meta.toml` | provenance (rig, chip, serial numbers, wiring, versions), `start_mode`, `end_reason`, `job_status`, measurement start/end, duration, energy, `stream_gap_ms`, control events |
| `trace_current_uA.npy`, `trace_bits.npy` | raw samples of the span: float32 uA and uint8 (bit n = `signal n`), 100 kS/s; deleted after `trace_retention_days` (currently 30 days) |
| `run.log` | log of the run |

If you need the traces, fetch them within the retention period.
`rig-analyze` recomputes `channels.csv` from a trace that still exists.
Results from older versions (`energy.csv`, `trace_<n>.npz`) remain readable,
but are not re-evaluated.

`rigctl check <job-id>` checks a finished job: files complete,
`end_reason` `end` or `max_duration`, `job_status = ok`, no clamped
cut, no end by the wall-clock emergency brake (`ended_by_wall_clock`),
`|stream_gap_ms|` at most `max(20 ms, 100 ppm * duration)`, schema 2.
Driven signals without edges, ignored events and DUT restarts
are notes, not errors, as is a trace deleted after the retention period
expired (both files gone); if only one of the two trace files is missing, the
check fails.

## Rules for reliable measurements

* **Attribute energy via signals, never via current thresholds.** The contrast
  between computing and waiting is only about 10 % on the RP2040
  ([finding](#findings-from-commissioning-2026-09)). Frame the measured work
  in its own signal; edges and integrals between edges
  are sample-accurate.
* **Quiet on the rail** (`INTERFACE.md` §2): LED off, do not send over UART
  during the span, keep peripherals constant instead of clocking them.
  Foreign loads show up as bimodal energy, not as spread.
* **Pin `rig_id`** when measurements are compared
  ([The rigs](#the-rigs)).
* **Make comparisons within one job where possible.** Repetitions
  within one job spread by 0.02 to 0.03 %, separate jobs (each
  freshly flashed and freshly powered) by 0.07 to 0.32 %
  ([measurements](#accuracy-and-spread-v050-2026-10-10)). If you compare across
  jobs, measure several jobs per variant.
* **The span totals** (row `total`) depend on the UART cut, which is
  accurate to a few milliseconds. If you need a sample-accurate span,
  evaluate your own signal (`INTERFACE.md` §6).
* **Wall-clock times** in `meta.toml` and job IDs come from the
  workstation's clock; durations and cut errors do not depend on it
  ([Clock](#operations-storage-notifications-clock)).

---

# Part B -- Measurement results of the rig

## Accuracy and spread (v0.5.0, 2026-10-10)

Measured with `rigctl selftest <rig> --runs 5`, two rounds on all four
rigs, 40 jobs in total, all passed. 50 ms after `!rig,start`, the selftest
firmware raises all eight signals in 20 frames of 100 ms each and sends `!rig,end` 50 ms
after the last edge; the cut errors follow from this
(`INTERFACE.md` §6, positive = cut too late).

| Quantity | RP2040 (rig-a, rig-c) | RP2350 (rig-b, rig-d) | Limit |
|---|---|---|---|
| Start cut `sync_start_error_ms` | -3.2 .. -2.0 ms | -3.1 .. -1.9 ms | +-20 ms |
| End cut `sync_end_error_ms` | -3.1 .. -0.2 ms | -3.1 .. -0.1 ms | +-20 ms |
| `stream_gap_ms` (absolute, max.) | 0.17 ms | 0.06 ms | `max(20 ms, 100 ppm * duration)` |
| Clamped cuts | none | none | -- |
| Spread `signal 7` e_high over 5 jobs | 0.25 .. 0.32 % | 0.07 .. 0.23 % | 0.5 % |

What this means for users:

* **The UART cut is 0.1 to 3.2 ms early**, the same on both chips.
  This only affects the span totals (row `total`), not edges and
  integrals between edges.
* **No lost samples** in 2 s spans: the offset of the sample stream
  changes by less than two tenths of a millisecond.
* **Spread between jobs 0.07 to 0.32 %** (standard deviation divided by
  median) of the energy per pulse -- about ten times more than between repetitions
  within one job (0.02 to 0.03 %, see below). Differences from about
  0.1 % are reliable within one job; across separate jobs only
  from about 0.5 % or with several jobs per variant.
* **The end after `max_duration_s` is sample-accurate:** 1 s, 3 s and 3900 s
  yielded exactly 100 000, 300 000 and 390 000 000 samples.
* **Long spans** (3900 s, 2026-10-10, `examples/rig_no_end`): all 39 000
  pulses counted, `stream_gap_ms` -25 and -37 ms (limit 390 ms). The last
  edge was within 1 ppm of where the DUT's clock predicts
  it -- the deviation is clock drift between PPK2 and host (6 to
  9 ppm), not sample loss. Evaluation afterwards takes a few seconds.
* **Cancellation** (`rigctl cancel`): the span ends about 1 s after the request;
  trace, `meta.toml` and `uart.csv` are kept, no evaluation is done.

## Differences between the boards

Energy of one selftest frame (`signal 7`, `e_high_uJ`, median over 10
jobs per rig, v0.5.0 selftest firmware, 2026-10-10):

| Rig | Board | Energy per frame | vs. base board |
|---|---|---|---|
| rig-a | Pico (RP2040) | 636.8 uJ | -- |
| rig-c | Pico W (RP2040) | 644.4 uJ | **+1.2 %** |
| rig-b | Pico 2 (RP2350) | 475.3 uJ | -- |
| rig-d | Pico 2 W (RP2350) | 488.0 uJ | **+2.7 %** |

The W boards draw more because the CYW43 radio chip is on the same 3V3 rail
-- even in power-down (WL_REG_ON stays low, `WIRING.md` §6). The
two boards of one `dut` are therefore **not interchangeable** when absolute
energies are compared. The RP2350 needs about 25 % less than the RP2040
for the same frame; that is a property of the chips, not a
measurement error.

## Findings from commissioning (2026-09)

Measured with the selftest firmware of that time; the statements still hold,
the absolute energies do not (different firmware).

**Time reference and pulse durations.** Signal-to-current offset +30 us (3 samples,
half-value of the current rise relative to the edge, Pico). Specified pulse durations
of 500, 2000 and 2500 us were measured on the Pico 2 with 0.00 % deviation;
the energy balance per frame (total vs. sum of the pulses) deviated by
0.01 %.

**Current thresholds are unsuitable for attribution.** On the RP2040 all clocks
keep running during `sleep_ms()`; the contrast between computing and waiting
is only about 10 %. A threshold on the raw current found 6953 Hz --
pure noise.

**Foreign loads are bimodal.** The onboard LED (2.63 mA) shifted the
energy per pulse by 10.5 % (4.52 vs. 4.09 mJ), in blocks following its
1 Hz cycle. Mean and standard deviation make this look like noise.

**No thermal drift.** Over 10 minutes (44 samples, `drift.py`)
mean current and energy per pulse drifted by -0.016 %. The order of the
measurements in a campaign therefore does not introduce a systematic error. The first
sample after power-on still contained the boot process (mean current
14289 instead of 16965 uA) and would have produced a spurious drift of +35 uA/min;
`rig-run` only measures from `!rig,start` anyway. The energy per pulse was
almost immune to the effect (0.16 % vs. 18 % for the mean current) -- the argument
for integrals between signal edges.

**Resolution within one job.** Repetition spread over 10
repetitions 0.02 to 0.03 % of the energy per pulse; two measurement points with
1.21 % difference were about forty times above the noise.

**Sample yield.** Before v0.5.0, the last 0.1 s block of the PPK2 was lost
at the end of every acquisition (96.7 % yield at 3 s). Since v0.5.0
`Ppk2Rig` reads with its own fetch thread, timestamps and counts every raw block and
discards nothing; for absolute energies of whole spans the old loss
would have been a shortfall of 3.3 %; integrals between edges were not
affected.

---

# Part C -- For server admins

## Installation, upgrade, versions

Everything else is in `deploy/INSTALL.md`. Short version:

    sudo rig-install              # latest tag from GitHub to /opt/hil-energy-rig
    sudo rig-install v0.5.0       # specific tag; "master" for a pre-release state
    rigctl version                # installed version, firmware stamp, latest tag

* `rig-install` builds the selftest firmware per DUT with the admin's pico-sdk and
  toolchain (`PICO_SDK_PATH`, default `~/work/pico-sdk`) to
  `/opt/hil-energy-rig/firmware/build/rig_selftest-<dut>.elf` (+ `.stamp`).
* It also builds `rig_selftest-rp2350-riscv.elf` (+ `.stamp`) if it finds a
  RISC-V toolchain on the admin's login `PATH` or in
  `~/.local/opt/riscv-toolchain/bin` ([toolchain](#toolchain-on-this-host)).
  Without one it warns, leaves this ELF as it is and still builds the Arm ELFs.
* **Every installation restarts `rigd`, even a repeat with
  the same tag; a running job is cancelled in the process.** Check
  `rigctl list` beforehand.
* A daily timer (`rig-version-check.timer`) reports new tags via
  `notify_hook`, but never installs anything itself.
* **Upgrade from 0.4.x** (`deploy/INSTALL.md`, "Upgrading from 0.4.x"): the
  installer moves from the old paths (table there) to
  `/opt/hil-energy-rig` and `/etc/hil-energy-rig/`, copies `rigd.toml`
  and `telegram.token`, replaces the udev rule and the profile.d script and
  comments out `selftest_e_step_uJ` in the registry (original as
  `rigs.toml.bak-<date>`). The old directories are left in place. Afterwards
  recalibrate (next section) -- also check `selftest_spread_pct`
  while doing so: values from 0.4.x do not fit the new firmware.

Configuration: `/etc/hil-energy-rig/rigd.toml` (spool, registry, log,
`trace_retention_days`, `notify_hook`, `rig_run`; template
`deploy/rigd.toml.example`). `rigd` reads config and registry **only at
startup**: after changes, `sudo systemctl restart rigd`.

## Registry and selftest

`/srv/rig/registry/rigs.toml` (template `deploy/rigs.toml.example`) describes
per rig `dut`, `probe_serial`, `ppk2_serial`, `wiring`, `logic_map`, `notes`
and the selftest limits. `dut` is one of `rp2040`, `rp2350`, `stm32f4x`,
`stm32f7x`; any other value is refused. Two optional keys select the openocd
configs: `openocd_interface` (the debug probe, default
`interface/cmsis-dap.cfg`) and `openocd_target` (default: the cfg of the
`dut`; replaces only the cfg path, `docs/DESIGN.md` §3). If a serial number
differs, `rig-run` aborts the job. Unknown keys are silently ignored -- there is no field for
the board variant (W or not); it is only in `notes`.

**Acceptance after every rewiring** (increment `wiring` first):

    rigctl selftest <rig> --runs 5

Five selftest jobs, pinned to the rig. Each job checks all eight
signals with their own pulse width (`signal n` falls after (n+1) ms, so a
swap is noticed), the common rising edge, the accuracy of the
UART cut (+-20 ms), and across the jobs the energy of `signal 7`:

| Key | Meaning | As of 2026-10-10 |
|---|---|---|
| `selftest_e_frame_uJ = [lo, hi]` | Band for the median of `signal 7` e_high (optional, Arm runs only) | +-1.5 % around the calibration median, per rig |
| `selftest_spread_pct` | Limit for the spread across the jobs (default 0.5 %) | 0.5 % on all rigs |

The bands only apply to the selftest firmware of the respective version
(`.stamp`); recalibrate after a new selftest firmware. Starting several
`rigctl selftest` at the same time (for example from a script) fails
if they start in the same second (`File exists` for the bundle name in
`staging/`); a few seconds apart is enough.

**RISC-V (RP2350 rigs):**

    rigctl selftest rig-b --arch riscv --runs 5

`--arch` (`arm`, the default, or `riscv`) picks `rig_selftest-<dut>.elf` or
`rig_selftest-<dut>-riscv.elf`; `riscv` on an RP2040 rig is refused (exit 2).
A run with a RISC-V ELF, also one given with `--elf`, prints the median frame
energy and skips the band, because the rig's band is an Arm number. The spread
check still applies.

**Checking a setup without a job:** `--dry-run` submits nothing.

    for r in rig-a rig-b rig-c rig-d; do rigctl selftest "$r" --dry-run; done

Per rig it prints the selftest ELF and its stamp, then checks a selftest
bundle against the live registry (`bundle`), prints the openocd commands
(`detect argv`, `program argv`) and lets openocd parse the configs without
opening the probe (`openocd config`), which is safe while `rigd` runs a job on
that rig. Exit 0 if all pass, 1 if a check fails, 2 if there is nothing to
check (unknown rig, missing or unreadable ELF). A pass does **not** prove that
detecting and flashing work: the config check stops before openocd's `init`,
so core select, halt guard and reset only run on hardware.

Run it on the workstation. A machine whose openocd has no `target/rp2350.cfg`
(see [toolchain](#toolchain-on-this-host)) fails the config check on all four
rigs, because RP2040 rigs try `rp2350` first; the selftest ELFs also have to
exist locally or be given with `--elf`.

## Operations: storage, notifications, clock

* **Storage:** a trace needs about 1.8 GB per hour of span (up to 7.2 GB
  at 4 h). `trace_retention_days` deletes traces from `done/` and `failed/`;
  CSVs, `meta.toml` and `run.log` are kept. Even after a cancelled job
  the trace is readable (`end_reason = "incomplete"`).
* **Notifications:** `rigd` calls `notify_hook` with
  `<event> <rig> <text>` (events `unhealthy`, `healthy`, `failures`,
  `daemon-down`). Included: `rig-telegram` (token in
  `/etc/hil-energy-rig/telegram.token`, readable only by `rigd`) and
  `rig-mail`. Setup and testing in `deploy/INSTALL.md`, "Notifications".
* **Users:** `deploy/add-rig-user.sh` creates an account and staging directory
  for submitters.
* **Clock:** this workstation cannot reach any NTP server (outbound UDP 123
  blocked; the gateway `192.168.202.1` responds, but has itself
  not been synchronized since 2024). Without correction the clock drifts away
  (2026-10-10: 10 min ahead). Wall-clock times in `meta.toml`, job IDs and logs
  are then shifted; measured values are not. The remedy is a reachable
  NTP server (IT) or a time source over HTTPS; do not set the clock during
  a running job.

## Toolchain on this host

| Tool | Version / location |
|----------|---------------|
| openocd  | 0.12.0+dev-gacff23f (fork raspberrypi/openocd, branch `rpi-common`), built into `~/.local/opt/openocd`, symlink in `~/.local/bin`; copied to `/opt/openocd` for `rigd` |
| arm-none-eabi-gcc | 10.3.1 (Ubuntu package) -- sufficient for Cortex-M33 / FPv5-SP-D16 |
| pico-sdk | 2.3.0 under `~/work/pico-sdk` |
| riscv-toolchain | `riscv-toolchain-16` from `raspberrypi/pico-sdk-tools` release `v2.3.1-0`, unpacked to `~/.local/opt/riscv-toolchain`, triple `riscv32-pico-elf`; needed only for the RISC-V selftest ELF (pico-sdk >= 2.3.0 finds the triple itself) |
| uv       | 0.5.20 |
| nRF Connect for Desktop | 5.4.0 AppImage under `~/.local/opt`, start via `nrfconnect` |

Ubuntu's openocd package (0.11) does **not** ship `target/rp2350.cfg`, and
upstream 0.12.0 does not either -- hence the Raspberry Pi fork. The build
needed `--enable-internal-jimtcl` (jimtcl comes along as a submodule) and
`git submodule update --init --recursive`. Cross-check:

    $ openocd -c "puts [find target/rp2350.cfg]; shutdown"
    /home/leo/.local/opt/openocd/bin/../share/openocd/scripts/target/rp2350.cfg

## Development: scripts, tests, firmware, release

| File               | Purpose |
|--------------------|-------|
| `rigd` / `rigctl` / `rig-run` | Spooler, CLI and executor -- see `docs/DESIGN.md` |
| `rig-analyze`      | Recompute `channels.csv` of a finished job from the stored trace |
| `client/rig-remote` | Client for submitters -- see `client/README.md` |
| `examples/`        | Example firmwares (source and binaries per DUT): the benchmark template `bench_crc32` with `bench_crc32_report.py`, and `rig_no_end` / `rig_no_start` for cancellation, long spans and start timeout -- see `examples/README.md` |
| `smoke_ppk2.py`    | PPK2 smoke test; output stays off unless `--power-on` is given. `--logic` evaluates `signal 0` .. `signal 7` |
| `flash.py`         | Flash an `.elf` with openocd through the debug probe, RP chip detection, `--power` (below) |
| `uart_collect.py`  | Collect UART lines from the probe bridge; shows banner and `!rig,start`/`!rig,end` |
| `drift.py`         | Long-term stability: mean current, window energy, energy per pulse for `--signals`, linear regression |
| `rig/`             | Shared modules: device discovery via VID/PID, PPK2 with its own fetch thread, UART protocol, analysis, logging |

Logs and CSVs of the manual tools land with a timestamp in `logs/`. The
order of the manual tools when commissioning a rig is given in
`WIRING.md` §7.

**Flashing by hand:** `uv run python flash.py <elf>`. It refuses an ELF of an
architecture the target does not run. Besides `--probe-serial`, `--power`,
`--no-verify` and `--no-reset`:

| Flag | Meaning |
|---|---|
| `--target` | `auto` (default), `rp2040`, `rp2350`, `stm32f4x`, `stm32f7x`, or any other openocd target script name without `.cfg` (plain recipe, ELF architecture not checked) |
| `--interface` | openocd interface script of the probe (default `interface/cmsis-dap.cfg`) |
| `--khz` | adapter speed; default is the target's (RP 5000 kHz, STM32 what the cfg sets) |

An STM32 board on its on-board ST-Link (untested on hardware):

    uv run python flash.py <elf> --target stm32f4x --interface interface/stlink.cfg --probe-serial <iSerial>

`--target auto` only tries the RP chips, so give `stm32f4x` or `stm32f7x`
yourself. Nothing then checks the family against the chip, and the wrong one
is not harmless (the F7 config clocks an F4 at 160 MHz while flashing).
`--probe-serial` is required because only Debug Probes are picked
automatically; for an ST-Link it is the 24-character uppercase hex iSerial.
`interface/stlink.cfg` needs ST-Link firmware J24 or newer
(`interface/stlink-hla.cfg`, deprecated, for older ones).

**Tests:**

    uv run pytest -q                  # without hardware, incl. fake-backend end-to-end through rigd
    rigctl selftest rig-a --runs 5    # with hardware

Two tests need `shellcheck` and are skipped without it.

**Building firmware** (only for development; for deployment
`deploy/install.sh` builds it itself):

    cd firmware
    cmake -S . -B build -G Ninja -DPICO_SDK_PATH=/home/leo/work/pico-sdk
    cmake --build build
    # -> build/rig_selftest.elf (PICO_BOARD=pico; -DPICO_BOARD=pico2 for the RP2350)
    # Hand-built firmware runs via rigctl selftest <rig> --elf <path>

    # RP2350 RISC-V, in its own build directory
    cmake -S . -B build-rp2350-riscv -G Ninja -DPICO_SDK_PATH=/home/leo/work/pico-sdk \
        -DPICO_PLATFORM=rp2350-riscv -DPICO_BOARD=pico2 \
        -DPICO_TOOLCHAIN_PATH=/home/leo/.local/opt/riscv-toolchain/bin -DPICO_GCC_TRIPLE=riscv32-pico-elf
    cmake --build build-rp2350-riscv

**Conventions:**

* Python exclusively via `uv` (`uv run python <script>.py`).
* Serial devices are found via USB VID/PID, never via `ttyACM0`:
  probe (`2e8a:000c`) and PPK2 (`1915:c00a`) both enumerate as CDC-ACM.
* The PPK2 output always starts off; `Ppk2Rig` switches it off again on every
  exit path.
* Result formats stay stable (`channels.csv` carries the schema number);
  plots belong to the respective benchmark, not here.

**Release:** bump the version in `pyproject.toml` and `rig/__init__.py` (a
test keeps both in sync), `uv lock`, push to `master`. The workflow
`.github/workflows/release.yml` runs the tests and then creates tag
`v<version>` and a GitHub release if the tag does not exist yet. Firmware
that includes `rig_marker` via FetchContent pins this tag.
