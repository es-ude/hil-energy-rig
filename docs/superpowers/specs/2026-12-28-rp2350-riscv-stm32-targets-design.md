# RP2350 RISC-V on the same die, STM32F4/F7 targets, selftest dry-run

Date: 2026-12-28 · Branch `feat/rp2350-riscv-stm32-targets` · no version bump in this branch

## 1. Purpose

Rigs `rig-b` (Pico 2) and `rig-d` (Pico 2 W) must run both builds of the same RP2350 die, Arm
Cortex-M33 (`PICO_PLATFORM=rp2350-arm-s`) and Hazard3 RISC-V (`PICO_PLATFORM=rp2350-riscv`), job
by job in any order, next to the RP2040 rigs `rig-a`/`rig-c`. This hardware is on the bench next
week. STM32F4 (Cortex-M4F) and STM32F7 (Cortex-M7) rigs come later: this branch prepares the
flash path, the registry and the wiring checklist for them. Several ST Nucleo boards are on
hand, but no STM32 rig is wired yet, so none of the STM32 code can be tested on hardware yet.
The why: the next measurement campaigns compare the Hazard3 RISC-V and the Cortex-M33 of the
same die now, and STM32F4/F7 later.

Why it is more than adding a target name: with today's command, a chip that runs a RISC-V image
answers `target/rp2350.cfg` with exit code 0 although nothing was halted, and the following
`program` fails. One RISC-V job would therefore break every later Arm job on that rig (§5.2).

## 2. Decisions taken with the user (2026-12-28)

| Topic | Decision |
|---|---|
| Arm vs RISC-V | **The architecture follows the ELF.** Every RP2350 rig takes both; the manifest keeps `dut = "rp2350"`; the ELF header decides, `meta.toml` records `arch` |
| Rejected | RISC-V as its own dut (`rp2350-riscv`): a board would be one or the other, switching means editing `rigs.toml`, the firmware's `chip=` would change (protocol change) |
| Priority | RP2350 Arm + RISC-V and RP2040 work on hardware next week; STM32 is preparation |
| STM32 scope | flash recipes, registry keys, WIRING.md checklist, all marked "not tested on hardware". ST-Link discovery in rigd, an STM32 firmware backend and a 4-signal selftest come later (§8) |
| STM32 boards | Nucleo boards, exact models not decided. WIRING.md gets a board-independent checklist plus one table per Nucleo board family (§5.9) |
| Workspace | git worktree, branch `feat/rp2350-riscv-stm32-targets` from `master`; design, plan and code committed there |
| Dry-run | new `rigctl selftest <rig> --dry-run`, run for every registered rig |

## 3. Goals, non-goals, anti-goals

**Goals**
- An Arm job, then a RISC-V job, then an Arm job on the same RP2350 rig each detect (old image
  halted), flash, verify and boot, with the same time budget, pump and kill behaviour as today.
- A RISC-V ELF submitted for an RP2040 (or any other wrong-architecture ELF) is refused at submit,
  with a message that names architecture and dut.
- `rig_marker` (the firmware library) and `rig_selftest` build and run for `rp2350-riscv`.
- Per rig in `rigs.toml`: openocd interface cfg, target cfg, probe serial (already there).
- STM32F4/F7 recipes that detect the right family and do not leave debug-in-low-power enabled
  for the measured run.
- `rigctl selftest <rig> --dry-run` shows and checks, per rig, everything a selftest would use
  without submitting a job.

**Non-goals:** running STM32 jobs through rigd (§8); a RISC-V variant of `examples/`;
upstream-openocd compatibility for the RP2350 recipe (§5.2, it needs the Raspberry Pi fork,
which is already a requirement); changing RP2040 behaviour.

**Anti-goals** (would make this a failure even if it works):
- A detect that reports success without having halted the old image (spec §4.3).
- Any change to the RP2040 openocd commands or to the budget/pump/kill code.
- Silent measurement corruption: an STM32 recipe that leaves DBGMCU low-power debug bits set
  for the measured run.

## 4. Constraints

- openocd on the rig host: `raspberrypi/openocd` branch `rpi-common` at `acff23f` (2026-03-18).
  The RP2350 recipe relies on this fork's availability machinery (`check-availability`,
  `become-available` events, `target_present`, a custom `ocd_process_reset_inner`), which
  upstream master does not have. The local macOS openocd (Homebrew 0.12.0) has no
  `target/rp2350.cfg` at all.
- The DUT is power-cycled before every job and settles 1.0 s, so the previous job's image runs
  when detect starts.
- `rig/flash.py` `_run` (budget, pump every `POLL_S`, kill and reap) stays byte-for-byte; only the
  argv changes.
- All facts below come from the research run of 2026-12-28 (openocd source at `acff23f`, RP2350
  datasheet, pico-sdk, ST UM1724/UM1974/RM0368, board schematics), adversarially re-checked.
  Not one of them is checked on hardware yet; §9 lists the checks. Claims, sources, quotes and
  verifier verdicts (70 confirmed, 7 corrected) are in
  `2026-12-28-rp2350-riscv-stm32-targets-research.md` next to this file. WIRING.md cites from
  there and carries the verifier's corrections. The exact Tcl of §5.2/§5.3 is this design's
  synthesis: the verifiers judged the claims, not the recommended command lines.

## 5. Design

### 5.1 One target table: `rig/targets.py` (new, pure data)

The supported duts are named today in three places (`flash.TARGETS`,
`session.EXPECTED_SYS_CLK_KHZ`, `rig_selftest-<dut>.elf`). Registry, manifest and flash all need
the per-dut facts, and `registry → flash → backends → registry` would be an import cycle, so the
table gets its own module with no imports from `rig`:

| dut | openocd target cfg | ELF arches | core names in openocd's examine line | adapter speed | extra -c before / after the target cfg |
|---|---|---|---|---|---|
| `rp2040` | `target/rp2040.cfg` | arm | `Cortex-M0+` | 5000 | none (unchanged) |
| `rp2350` | `target/rp2350.cfg` | arm, riscv | `Cortex-M33`; RISC-V via the active-core echo | 5000 | before: `set USE_CORE {cm0 cm1 rv0 rv1}` |
| `stm32f4x` | `target/stm32f4x.cfg` | arm | `Cortex-M4` | none: the cfg manages it | after: examine-end override (§5.3) |
| `stm32f7x` | `target/stm32f7x.cfg` | arm | `Cortex-M7` | none | after: examine-end override (§5.3) |

Detection order for chip auto-detection stays `rp2350`, then `rp2040`. `session.py`
`EXPECTED_SYS_CLK_KHZ` stays where it is (STM32 clocks are the firmware's choice, so no entry
and no check).

### 5.2 RP2350: one config for both architectures

`USE_CORE {cm0 cm1 rv0 rv1}` before `target/rp2350.cfg` configures both slots with both
architectures. The fork then examines whichever architecture is active. On the Arm side it
behaves exactly like today's default (cm0/cm1 SMP, SYSRESETREQ with vector catch). On the RISC-V
side it behaves exactly like `target/rp2350-riscv.cfg` (rv0/rv1 SMP, ndmreset with haltreq; both
harts halt). openocd never writes ARCHSEL, and it does not check `e_machine`, so the ELF's
architecture does not change the openocd recipe.

Two guards, because the fork does not provide them:
1. **Select the active core.** The cfg ends with `targets rp2350.cm0`, and the flash bank only
   moves to rv0. While RISC-V is active, `program` would find no flash bank and verify would
   fail. After `init`: `if {[rp2350.rv0 was_examined]} {targets rp2350.rv0}`.
2. **Prove the halt.** `reset halt` silently skips targets that are not present. So rc 0 alone
   proves nothing. After `reset halt`: `if {[[target current] curstate] ne {halted}} {shutdown error}`.

Commands (prefix = `-f <interface> -c "adapter serial <S>" -c "set USE_CORE {cm0 cm1 rv0 rv1}" -f
target/rp2350.cfg -c "adapter speed 5000"`):

- detect: `init`, select, `reset halt`, halt guard, `echo "rig-active-core [target current]"`,
  `shutdown`. rc 0 now means "RP2350 answered and core 0 is halted". The echo tells the log which
  architecture the old image ran (`rp2350.cm0` vs `rp2350.rv0`).
  - The guard echoes a marker before failing: `{echo "rig-not-halted [target current]"; shutdown error}`.
    `detect_chip` turns that marker into its own `FlashError` ("rp2350 answered but rp2350.rv0
    did not halt"), with openocd's output, and does **not** fall through to rp2040. Otherwise
    the likeliest failure of this untested recipe would surface as "no known chip … is the DUT
    powered?" with RP2040 output.
- program: `init`, select, `program {<elf>} verify`, `poll off`, `if {[catch {reset run} e]} {echo "rig-reset-unconfirmed $e"}`, `shutdown`.
  A failed write or verify still exits non-zero. The final reset is wrapped in `catch`:
  - After a flash of the other architecture, the bootrom finds the image's IMAGE_DEF, writes
    ARCHSEL and reboots by watchdog within about 1 ms. openocd is still inside its reset proc
    (50 ms sleeps, AP reads), so the reset can report an error although the new image boots.
  - If the reset really failed, the image does not boot and the job fails on the missing
    banner, which is slower but still loud.
  - The caught error is echoed as `rig-reset-unconfirmed <error>`. The hand tool warns on it
    and still exits 0; rig-run relies on the banner.
  - The hand tool's `verify=False` drops `verify`. `reset=False` drops `poll off` and
    `if {[catch {reset run} e]} {echo "rig-reset-unconfirmed $e"}`, so the chip stays halted for a debugger. `shutdown` always ends the
    sequence, which is the `exit` of today's form.

The RP2040 commands stay exactly as today: `init; reset halt; shutdown` and
`program {<elf>} verify reset exit`.

Boot path note for `INTERFACE.md`: after a POR, the bootrom always starts on Arm (ARCHSEL resets
to its OTP default). With a RISC-V image in flash it then switches and reboots, about 1 ms. That
happens inside the 1.0 s settle, and in `start = "boot"` inside the measured startup.

### 5.3 STM32F4/F7

Prefix: `-f <interface> -c "adapter serial <S>" -f target/stm32f<4|7>x.cfg -c "stm32f<4|7>x.cpu
configure -event examine-end { mmw 0xE0042004 0 0x7; mmw 0xE0042008 0x1800 0 }"`. There is no
`adapter speed`: the cfg sets 2000 kHz, `reset-start` sets 2000 again, and `reset-init` boosts the
PLL and the speed for flashing. detect: `init; reset halt; shutdown`. program:
`program {<elf>} verify reset exit`.

- **Interface.**
  - At `acff23f`, `interface/stlink.cfg` is the dapdirect `st-link` driver. It needs ST-Link
    firmware J24 or newer.
  - Older firmware needs `interface/stlink-hla.cfg`, which is deprecated.
  - The Raspberry Pi Debug Probe uses `interface/cmsis-dap.cfg`.
  - `adapter serial` works with all three. For an ST-Link it is the 24-character uppercase hex
    iSerial.
- **Reset.** Both probes reset through SYSRESETREQ with the stock cfgs. No `reset_config` is
  added: the Debug Probe has no reset line, and declaring SRST would stop SYSRESETREQ.
- **examine-end override.**
  - The stock handler sets DBGMCU_CR DBG_SLEEP|DBG_STOP|DBG_STANDBY. That keeps the clocks
    running in Sleep, Stop and Standby, and the bits survive every reset except POR.
  - It fires at `init` and inside every reset, including program's final `reset run`, so the
    measured run in `start = "uart"` would inherit it.
  - The override clears the three bits and keeps the watchdog freeze.
  - Strictly, only program needs it, because program's own examine-end overwrites whatever
    detect left. In detect, the stock handler could help keep the link to an old image that
    sleeps in the milliseconds between `init` and `reset halt`.
  - **Choice: one prefix per target, override in both steps**, so detect and program cannot
    drift apart. That benefit only covers that millisecond window, and after a POR the bits
    are 0 anyway.
  - Checked locally on openocd 0.12.0, config-only (cmsis-dap and stlink, f4x and f7x):
    `cget -event examine-end` returns the override body.
- **Family check is mandatory.**
  - Over cmsis-dap and st-link, `stm32f4x.cfg` connects to an F7 and the reverse, so rc 0 says
    nothing about the family.
  - A wrong family is not harmless either: f7x's reset-init clocks an F4 at 160 MHz.
  - Detect therefore requires the core name in the `[stm32f4x.cpu] Cortex-M4 r0p1 processor
    detected` line. It matches the name only, never `rNpM`, and ignores the M7 erratum warnings.

### 5.4 Detection and identification (`rig/flash.py`)

`detect_chip` keeps its budget-sharing loop over candidate targets and gains identification:

- The core name is parsed from the `processor detected` line.
  - If it belongs to another target, detect returns that dut, so rig-run's existing check
    reports "detected chip stm32f7x, registry says stm32f4x".
  - A core name that no target knows raises `FlashError`.
  - If there is no line: STM32 targets raise `FlashError`. RP targets return the tried dut:
    the DP version already separates them, and with RISC-V active there is no such line.
- The RP2350 active-core echo is logged: `chip detected: rp2350 (RISC-V, old image halted)`.
- `OpenocdFlasher` (built from the registry entry) uses candidates `rp2350, rp2040` for RP rigs,
  so their behaviour stays as today. STM32 rigs use only their own target.

### 5.5 ELF architecture

`elf_arch(path) -> "arm" | "riscv"` reads the ELF header:
- the magic, ELFCLASS32, little-endian;
- `e_machine` 40 (EM_ARM) or 243 (EM_RISCV).

Anything else is an error that names the actual `e_machine`.

- **Submit** (`manifest.validate_bundle`, the public entry): the ELF must be one of the dut's
  arches. Message: `elf is riscv, rp2040 runs arm only`. rig-run does not re-check.
- **rig-run** writes `arch` into `meta.toml` next to `elf` (preflight).
- **Hand tool `flash.py`**, its own entry: it checks the ELF against the target (after
  auto-detect if `--target auto`). It gains `--interface` (default `interface/cmsis-dap.cfg`).
  - `--target` stays free-form. `auto` or a dut of the table uses that dut's recipe.
  - Any other name keeps today's behaviour exactly: `target/<name>.cfg`, 5000 kHz,
    `program … verify reset exit`, and no ELF-arch check (logged as skipped).
  - Probe auto-pick still only finds Debug Probes, so ST-Link needs `--probe-serial`.
- Test fixtures that write `b"\x7fELF"` as a dummy ELF move to a minimal valid 52-byte header,
  through one shared helper.

### 5.6 Registry (`rig/registry.py`, `deploy/rigs.toml.example`)

| key | default | rule |
|---|---|---|
| `dut` | required | must be a key of the target table, else `RegistryError` listing the known duts |
| `openocd_interface` | `interface/cmsis-dap.cfg` | non-empty string |
| `openocd_target` | the dut's cfg from §5.1 | non-empty string; overrides only the cfg path. The recipe (core check, extra -c) still follows the dut |
| `probe_serial` | required | unchanged; becomes `adapter serial` |

`rigs.toml.example` gets the new dut list in its header comment and a commented-out STM32 entry
(Nucleo-F446RE, `openocd_interface = "interface/stlink.cfg"`), marked as not runnable through rigd
yet. `hw.py` passes interface and target cfg into `OpenocdFlasher`. The health check stays
Debug-Probe-only: an ST-Link rig would report "probe not on the bus", which is documented (§8).

### 5.7 Selftest: `--arch` and `--dry-run` (`rig/ctl.py`, `rig/selftest.py`)

- `--arch {arm,riscv}` (default `arm`):
  - Picks `rig_selftest-<dut>.elf` (unchanged name for arm) or `rig_selftest-<dut>-riscv.elf`.
  - `--arch riscv` on an rp2040 rig exits 2 with the reason.
  - The registry band `selftest_e_frame_uJ` applies to Arm runs only. A RISC-V run prints its
    median frame energy and skips the band, because the same rig's band is an Arm number.
  - The spread check applies to both.
- `--dry-run` submits nothing. For the rig it prints and checks:
  1. the ELF and its `.stamp`;
  2. a selftest bundle built in a temporary directory and run through `validate_bundle` against
     the live registry;
  3. the exact detect and program argv (shell-quoted);
  4. an openocd config check: the prefix plus `-c shutdown`. That parses the interface cfg, the
     target cfg, `USE_CORE` and the event override on the host's openocd without opening the
     probe, so it is safe while rigd runs a job on that rig.

  Exit 0 if all pass, else 1. "Each registered unit" = run it per `rig_id` (a shell loop).

  What a passing dry-run does **not** prove:
  - The config check stops before `init`, so the post-init Tcl (core select, halt guard,
    `if {[catch {reset run} e]} {echo "rig-reset-unconfirmed $e"}`) only runs on hardware (§9). A Tcl syntax error in those `-c` strings
    is caught only by the unit tests that pin the argv.
  - The real units are the live registry `/srv/rig/registry/rigs.toml` on the rig host with the
    fork's openocd. Locally, all four RP rigs fail the config check by design: Homebrew 0.12.0
    has no `rp2350.cfg`, and rp2350 is the first detect candidate on RP2040 rigs too. Selftest ELFs are not in git (`firmware/build*/`), so a local
    run needs a local build or `--elf`.

### 5.8 Firmware

- **`rig_hw_pico.c`.** Under `#if defined(__riscv)` (not `PICO_RP2350`, which is set for both
  platforms):
  - No PPB access: any load or store to 0xE000EDFC/0xE0001000/0xE0001004 bus-faults on Hazard3.
  - `rig_hw_init` enables `mcycle` by clearing `mcountinhibit.CY` (`csrci 0x320, 1`). The bootrom
    leaves it inhibited.
  - The banner reports `dwt_cyccnt=no`, which is honest: there is no DWT.
  - `INTERFACE.md` §7 documents `mcycle` as the RISC-V cycle source.

  `chip=` stays `rp2350` and the 150 MHz default stays.
- **`firmware/CMakeLists.txt`:** comment for `-DPICO_PLATFORM=rp2350-riscv -DPICO_BOARD=pico2`,
  in a separate build directory. Switching platform inside a build dir is a CMake FATAL_ERROR.
- **`deploy/install.sh`:**
  - Builds `rig_selftest-rp2350-riscv.elf` (+ `.stamp`) in `firmware/build-rp2350-riscv` when a
    RISC-V toolchain is found.
  - Lookup, my call:
    - install.sh runs as root under sudo, and `as_admin` is `sudo -u <admin> -H`, not a login
      shell. So neither the admin's PATH nor a `PICO_TOOLCHAIN_PATH` set in their shell reaches
      cmake.
    - The toolchain is therefore found the way `uv` already is: through the admin's login shell
      (`sudo -u <admin> -i bash -lc 'command -v <triple>-gcc'`), for the triples pico-sdk
      searches (`riscv32-pico-elf`, `riscv32-unknown-elf`, `riscv32-corev-elf`,
      `riscv-none-elf`).
    - Fallback is the fixed location `$ADMIN_HOME/.local/opt/riscv-toolchain/bin`, next to the
      openocd build.
    - The found directory goes to cmake as `-DPICO_TOOLCHAIN_PATH`, and its triple as
      `-DPICO_GCC_TRIPLE`.
  - Without one it warns and still builds the Arm ELFs.
  - README's toolchain table gets the row: `riscv-toolchain-16` from `raspberrypi/pico-sdk-tools`
    `v2.3.1-0`, prefix `riscv32-pico-elf`.

### 5.9 Documentation

- **`WIRING.md` §8 "STM32 (prepared, not commissioned)":** the board model is not decided, so
  the section has two layers:
  1. A board-independent checklist: PPK2 on the MCU's own VDD node behind the opened IDD jumper,
     never on the regulator side; logic VCC on the same node; SWD; UART 115200 8N1; D0..D3 on
     four consecutive pins of one GPIO port; common GND; board USB always plugged in; power-on
     order; acceptance; hygiene.
  2. One table per Nucleo board family, from the research table. The board-level items (IDD
     jumper, headers, ST-Link wiring) hold for every model of the family. The MCU-dependent
     items (free pins, Ethernet PHY) were checked only for the models named, and the section
     says to re-check them in the board's user manual for any other model.
     - Nucleo-64, MB1136: checked for F401RE/F411RE/F446RE.
     - Nucleo-144, MB1137: checked for F746ZG/F767ZI.

  The tables cover:
  - IDD jumper removed (JP6 / JP5), PPK2 VOUT on the VDD node (CN7-5; MB1137: the jumper's
    VDD-side pin, found by continuity to CN11-5, because the morpho headers are not populated);
  - logic VCC on the same node;
  - SWD through the on-board ST-Link (jumpers ON) or the Debug Probe on the target-side pins
    2/4 of the selector header (jumpers OFF);
  - UART 115200 8N1 through the ST-Link VCP (USART2 PA2/PA3, USART3 PD8/PD9);
  - D0..D3 = PC6..PC9 (Nucleo-64, CN10) and PD4..PD7 (Nucleo-144, Zio CN9). This is my call:
    four consecutive, free, header-reachable pins on one port, so one BSRR write switches them
    together;
  - common GND, board USB always plugged in (an unpowered ST-Link would load the DUT), power-on
    order;
  - acceptance: VDD ≈ 0 V with the PPK2 off, continuity;
  - measurement hygiene: LEDs, MCO into PH0, the PHY REF_CLK on PA1, DBGMCU, debug domain;
  - each fact with its source.

  The Discovery F4 gets one line on why it is left out: its 3 V rail versus the rig's
  `VDD_V = 3.3` energy maths, and its ST-Link VCP is not wired to the MCU.
- **`DESIGN.md`:** §3 the new registry keys and the target table; §6 step 3 the per-target
  recipe and the halt guard; §9 the hardware checks of §9 below.
- **`INTERFACE.md`:** the architecture follows the ELF; `meta.toml` `arch`; RISC-V boot path
  note; §7 `mcycle`.
- **README:** toolchain, the hand tool flags, `selftest --arch/--dry-run`.

## 6. Approaches considered

1. **The architecture follows the ELF (chosen).** One recipe per chip. No registry or protocol
   change for RP2350. Any RP2350 rig serves both builds.
2. **RISC-V as its own dut.** Rejected by the user (§2).
3. **Per-architecture cfgs (what Raspberry Pi's pico-vscode does).**
   - Try `rp2350.cfg` with a cm0 halt guard, then `rp2350-riscv.cfg` with an rv0 guard, and
     program with the cfg of the architecture active at detect.
   - Rejected as the primary recipe: it doubles the openocd runs per detect, and it makes the
     cross-architecture program retry hit the wrong cfg.
   - Kept as the documented fallback if §9 check 1 fails on hardware.

## 7. Testing

TDD per change. Each test pins behaviour that could break and that someone relies on:

- **flash:**
  - exact argv per target: RP2040 pinned byte-for-byte to today's (baseline before any change:
    the full suite on `master` in this worktree);
  - RP2350: `USE_CORE` before the cfg, select + halt guard + echo in detect, the program sequence;
  - STM32: no `adapter speed`, the override after the cfg;
  - identification: F7 core under the F4 cfg returns `stm32f7x`; unknown core raises; STM32
    without a core line raises; RP without one returns the tried dut;
  - the `rig-not-halted` marker raises its own error, and rp2040 is not tried after it;
  - hand tool: an unknown `--target` name gets today's argv; RP2350 with `verify=False`,
    `reset=False` stays halted;
  - the existing budget/pump/kill tests unchanged and green.
- **`elf_arch`:** arm, riscv, not ELF, ELF64, big-endian.
- **manifest:** a RISC-V ELF on rp2040 is refused at submit; on rp2350 it is accepted.
- **registry:** defaults and overrides of the new keys; unknown dut refused; the example file
  still parses (and its commented STM32 entry stays commented).
- **run (fake e2e):** `meta.toml` carries `arch`.
- **ctl:**
  - `--arch riscv` picks the RISC-V ELF and is refused on rp2040;
  - the RISC-V band is skipped;
  - `--dry-run` submits nothing, prints both argvs and reports the config check (subprocess
    faked).
- **firmware:** the host test stays green. Compile check of `rig_selftest` for
  `rp2350-arm-s`/`rp2040` with the local arm toolchain and pico-sdk, and for `rp2350-riscv` with
  Raspberry Pi's prebuilt RISC-V toolchain downloaded into the scratchpad (needs the user's OK).

Then `uv run pytest -q` complete, and `rigctl selftest <rig> --dry-run` for rig-a..rig-d:
- locally against `deploy/rigs.toml.example`. The Homebrew openocd 0.12.0 must fail the config
  check for rp2350, which shows the check works.
- on the rig host from a temporary checkout (no install, no job), if the user agrees.

## 8. Deferred (and why)

| Item | Why later |
|---|---|
| ST-Link in rigd: health, VCP UART lookup, udev rules for VID 0483 | needs an STM32 rig to test; the research has the PID → VCP-interface table (0x374b/0x374e/0x374f: interface 2; 0x3752: 1; 0x3753/0x3757: two VCPs at 1 and 4; 0x3748: none) |
| STM32 `rig_marker` backend + `rig_selftest`, 4-signal selftest | no firmware backend exists; the selftest checks all eight signals, and STM32 wiring has D0..D3 |
| STM32 `start = "uart"` hygiene beyond DBGMCU: openocd leaves C_DEBUGEN, TRCENA and the DAP power-up request set until POR | the current cost is unknown (no ST source). Choose between a PPK2 power cycle after flashing (run.py) and requiring `start = "boot"` once it is measured |
| Connect-under-reset (NRST) for ST-Link rigs | only needed for old images that sleep in Stop/Standby or remap SWD; only possible with NRST wired |
| DEV_ID check (DBGMCU_IDCODE) | the core name already separates F4 from F7; DEV_ID would also catch other M4/M7 families |
| `riscv set_reset_timeout_sec` | the default 30 s fits inside the 60 s budget; tune after hardware |
| A per-architecture selftest band | set once RISC-V selftest numbers exist |

## 9. Hardware checks (next week, rig-a..rig-d)

0. The halt guard and core select behave as traced: `rig-active-core` reads `rp2350.cm0` with
   an Arm image and `rp2350.rv0` with a RISC-V image, and no `rig-not-halted`.
1. On rig-b and rig-d, run an Arm, then a RISC-V, then an Arm selftest job. Check that:
   - detect logs the right active core;
   - the old image is halted (no banner between detect and program);
   - program verifies;
   - the new image boots in both directions.
2. Cross-architecture auto-switch works, i.e. OTP `BOOT_FLAGS0.DISABLE_AUTO_SWITCH_ARCH` and
   secure boot are unset (check 1 shows it).
3. RP2040 rigs: the rp2350 attempt with the four-core `USE_CORE` still fails cleanly and rp2040
   is detected; `setup_s.detect` comparable to before.
4. `rigctl selftest rig-b --arch riscv --runs 5` and the same on rig-d pass. Record the median
   frame energy.
5. The examine log lines match what the parser expects (`Cortex-M33 r1p0 processor detected`;
   `Examined RISC-V core`).
6. `rigctl selftest <rig> --dry-run` on the rig host passes for all four rigs.

## 10. Left to the builder

Function and helper names, the exact messages (except those quoted above), where the ELF test
helper lives, the dry-run's output layout, the wording of the docs, and the commit split.
