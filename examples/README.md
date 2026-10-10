# Example firmwares

Three small firmwares built on `rig_marker` (`firmware/rig_marker/`,
`INTERFACE.md` §4):

| Firmware | What it does | Use it for |
|---|---|---|
| `bench_crc32` | Compares two CRC-32 implementations over the same 4 KiB buffer in one job: bitwise on `signal 0`, table-driven on `signal 1`, an idle window on `signal 2` as the baseline; 100 interleaved rounds, then `!rig,end` | **Template for your own benchmark**; shows how to frame work with signals and read the results |
| `rig_no_end` | `rig_init`, `!rig,start` after 100 ms, then a 10 ms pulse with compute load on `signal 0` every 100 ms, forever; never `!rig,end` | Testing cancel (`rigctl cancel`), the end after `max_duration_s`, long spans |
| `rig_no_start` | `rig_init` (`boot`/`spec`), never `!rig,start`; `signal 0` high for 10 ms per second as a sign of life | Testing "no measurement start within `timeout_s`" and the release of the rig afterwards |

Ready-built binaries per DUT are in `bin/` (pico-sdk 2.3.0,
arm-none-eabi-gcc 10.3.1):

| DUT | Files |
|---|---|
| `rp2040` (Pico, Pico W) | `bin/bench_crc32-rp2040.elf`, `bin/rig_no_end-rp2040.elf`, `bin/rig_no_start-rp2040.elf` |
| `rp2350` (Pico 2, Pico 2 W) | `bin/bench_crc32-rp2350.elf`, `bin/rig_no_end-rp2350.elf`, `bin/rig_no_start-rp2350.elf` |

## Building

    cmake -S examples -B examples/build/rp2040 -G Ninja -DPICO_SDK_PATH=$HOME/work/pico-sdk -DPICO_BOARD=pico
    cmake -S examples -B examples/build/rp2350 -G Ninja -DPICO_SDK_PATH=$HOME/work/pico-sdk -DPICO_BOARD=pico2
    cmake --build examples/build/rp2040 && cmake --build examples/build/rp2350
    # -> examples/build/<dut>/<name>.elf; copy to bin/<name>-<dut>.elf

## Bundles

Each job is a directory with `firmware.elf` (the matching file from `bin/`)
and `manifest.toml` (`INTERFACE.md` §5). `config_id` must match the
firmware's name (its `spec` line). Pin `rig_id` when you compare results:
the W boards draw more than their base boards (README, "Differences between
the boards"). `rigctl submit` moves the bundle out of `staging/`; create it
again for a repeat.

## bench_crc32: a complete benchmark

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "test"
config_id = "bench_crc32"

[rig]
dut    = "rp2350"
rig_id = "rig-b"

[measurement]
max_duration_s = 5       # upper bound; the firmware ends the span after 1.1 s
timeout_s      = 60
```

How it is built (`bench_crc32.c`), and why:

* **One signal per variant.** `signal 0` is high exactly while
  `crc32_bitwise()` runs, `signal 1` while `crc32_table()` runs. The rig
  reports duration and energy per call as the median over all complete
  pulses -- no current threshold involved.
* **An idle window as the baseline.** `signal 2` is high while the board
  sleeps for 1 ms each round. Its mean current is what flows anyway; the
  report subtracts it to get the energy the work itself costs.
* **Both variants interleaved in one job.** Repeats within a job scatter about
  ten times less than separate jobs, and slow drift affects both variants
  equally.
* **Quiet rail during the span.** Buffer, lookup table and a check that both
  implementations agree are prepared before `rig_init`; the check is reported
  in the `spec` line (`crc_ok=1`). No UART traffic between `!rig,start` and
  `!rig,end`.
* **Absolute timing.** Every round starts at a fixed point (`sleep_until`), so
  the span is always 50 + 100 * 10 + 50 ms = 1.1 s.

Evaluate the results (one or more `channels.csv`, e.g. one per board):

    uv run python examples/bench_crc32_report.py results/<job-id>/channels.csv

Measured on 2026-10-10 (v0.5.0, jobs `20261010-195211-leo-653d`, `-7d5a`,
`-ec4b`, `-d3ee`):

| Rig | Board | bitwise: t / E / above idle | table: t / E / above idle | Idle | bitwise / table (time, energy above idle) |
|---|---|---|---|---|---|
| rig-a | Pico (RP2040, 125 MHz) | 1550 us / 128.6 uJ / 15.8 uJ | 430 us / 36.0 uJ / 4.7 uJ | 22.1 mA | 3.6x, 3.3x |
| rig-c | Pico W (RP2040) | 1540 us / 129.5 uJ / 15.0 uJ | 430 us / 36.0 uJ / 4.1 uJ | 22.5 mA | 3.6x, 3.7x |
| rig-b | Pico 2 (RP2350, 150 MHz) | 1010 us / 60.0 uJ / 9.8 uJ | 270 us / 16.3 uJ / 2.9 uJ | 15.1 mA | 3.7x, 3.4x |
| rig-d | Pico 2 W (RP2350) | 1010 us / 61.2 uJ / 9.0 uJ | 270 us / 16.7 uJ / 2.7 uJ | 15.7 mA | 3.7x, 3.3x |

What the numbers say:

* The table version is about 3.6-3.7x faster on both chips and needs about a
  third of the energy above idle.
* Most of the energy of a call is baseline: on the RP2040 the busy current is
  only about 14 % above the sleeping current (25.2 vs 22.1 mA), because the
  clocks keep running in `sleep_us()`. Comparing total energies alone would
  hide most of the difference between the variants.
* The durations are multiples of the sample period (10 us), so a 270 us pulse
  is resolved to about 4 %. For short work, run it several times inside one
  pulse and divide.
* The W boards draw 0.4-0.6 mA more at idle (the CYW43 on the same rail); the
  work itself costs about the same.

## rig_no_end and rig_no_start: testing the rig

**End after `max_duration_s`** -- expect `end_reason = "max_duration"`,
`duration_s` exactly 3.0 (300000 samples), 30 pulses of 10 ms, `rigctl check`
passes:

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "test"
config_id = "rig_no_end"

[rig]
dut    = "rp2350"
rig_id = "rig-b"

[measurement]
max_duration_s = 3
timeout_s      = 60
```

**Cancel** -- as above with `max_duration_s = 600`; while it measures, run
`rigctl cancel <job-id>`. Expect: job canceled, `meta.toml` written, supply
off, the next job on that rig runs normally.

**Long span** -- as above with `max_duration_s = 3900` (65 min, trace about
2 GB). Expect `end_reason = "max_duration"`, about 39000 pulses,
`|stream_gap_ms|` below `max(20 ms, 100 ppm * duration)` = 390 ms, `rigctl
check` passes.

**No measurement start** -- `timeout_s` must be longer than settling,
flashing and booting (about 3 s together), or the job already fails there:

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "test"
config_id = "rig_no_start"

[rig]
dut    = "rp2350"
rig_id = "rig-b"

[measurement]
max_duration_s = 10
timeout_s      = 15
```

Expect: job in `failed/` with `error = "no measurement start within
timeout_s=15 (...)"`; the next job on that rig runs normally.

### Checked on hardware (2026-10-10, v0.5.0, rig-a and rig-b)

| Test | rig-a (RP2040) | rig-b (RP2350) |
|---|---|---|
| `rig_no_start`, `timeout_s = 15` | `20261010-173511-leo-b1ca`: "no measurement start within timeout_s=15" | `20261010-173511-leo-c44b`: same |
| `rig_no_end`, `max_duration_s = 3` (next job) | `20261010-173539-leo-b3ab`: `max_duration`, 3.0 s, 30 pulses of 10.01 ms, check passed | `20261010-173539-leo-4ce1`: `max_duration`, 3.0 s, 30 pulses of 10.00 ms, check passed |
| `rig_no_end`, `rigctl cancel` after ~21 s | `20261010-174208-leo-3ecc`: `end_reason = "canceled"`, span ends 1.1 s after the request, meta and trace written; next job `20261010-174256-leo-2389` passed | `20261010-174208-leo-8778`: same; next job `20261010-174256-leo-6cff` passed |
| `rig_no_end`, `max_duration_s = 3900` | `20261010-174316-leo-79ef`: `max_duration`, 390000000 samples, 39000 pulses, `stream_gap_ms` -25.1, check passed | `20261010-174316-leo-d51b`: same, `stream_gap_ms` -36.6 |

On the RP2040 the pulse overruns by one sample (10 us): the compute load
checks its deadline after every iteration, and one iteration costs a few
microseconds on the M0+ (software float).

The long span in detail: over the 65 min `rig-run` used a steady 11 % CPU
(maximum 11.0 %) and 43 MB RSS; the trace grew by 1.80 GB per hour (1.95 GB for
3900 s); the analysis after the end took 3 to 4 s. A canceled job is not
analysed (no `channels.csv`), and `rigctl check` reports it as failed.
