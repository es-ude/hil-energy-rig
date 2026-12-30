# RP2350 RISC-V, STM32F4/F7 targets, selftest dry-run: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Any RP2350 rig flashes and verifies Arm and RISC-V ELFs job by job, the architecture following the ELF. STM32F4/F7 get flash recipes and registry keys. `rigctl selftest` gains `--arch` and `--dry-run`.

**Architecture:** A new pure-data module `rig/targets.py` holds one row per dut (cfg, ELF arches, core names, adapter speed, extra `-c`, recipe). `rig/flash.py` builds every openocd argv from that row, without touching the budget/pump/kill code. `rig/elf.py` reads the ELF header once at submit. The firmware swaps DWT for `mcycle` under `__riscv`.

**Tech Stack:** Python 3.13 (uv, pytest), openocd (raspberrypi `rpi-common` fork at `acff23f` on the rig host), pico-sdk 2.x C firmware, bash 3.2-compatible `install.sh`.

**Spec:** `docs/superpowers/specs/2026-12-28-rp2350-riscv-stm32-targets-design.md`. Research behind it: `docs/superpowers/specs/2026-12-28-rp2350-riscv-stm32-targets-research.md`. Read the spec before every task. Cite the research file wherever a doc task needs a source.

## Global Constraints

- RP2040 openocd argv stays byte-for-byte as today. Detect is `openocd -f interface/cmsis-dap.cfg -c "adapter serial <S>" -f target/rp2040.cfg -c "adapter speed 5000" -c "init; reset halt; shutdown"`. Program is the same prefix plus `-c "program {<elf>} verify reset exit"`.
- `rig/flash.py`: `_run`, `_pause`, `FlashTimeout`, `OPENOCD_MAX_S = 60`, `POLL_S = 0.02`, `RETRY_PAUSE_S = 0.5` stay byte-for-byte. The tests `test_budget_kills_a_hanging_openocd`, `test_exhausted_budget_starts_no_openocd`, `test_retries_share_one_budget`, `test_pump_runs_while_openocd_works`, `test_pump_exception_kills_openocd`, `test_retry_pause_keeps_pumping` stay green; only their calls change.
- `DETECT_ORDER = ("rp2350", "rp2040")`.
- Exact Tcl strings (copy verbatim):
  - USE_CORE: `set USE_CORE {cm0 cm1 rv0 rv1}`
  - select: `if {[rp2350.rv0 was_examined]} {targets rp2350.rv0}`
  - halt guard: `if {[[target current] curstate] ne {halted}} {echo "rig-not-halted [target current]"; shutdown error}`
  - active-core echo: `echo "rig-active-core [target current]"`
  - F4 override: `stm32f4x.cpu configure -event examine-end { mmw 0xE0042004 0 0x7; mmw 0xE0042008 0x1800 0 }`
  - F7 override: the same with `stm32f7x.cpu`
- ELF arch error message: `elf is <arch>, <dut> runs <arches joined by " or "> only`, e.g. `elf is riscv, rp2040 runs arm only`.
- RISC-V selftest ELF name: `rig_selftest-<dut>-riscv.elf`. Arm keeps `rig_selftest-<dut>.elf`.
- No new dependencies. No version bump. Python is run only through `uv run`.
- `install.sh` functions above the `RIG_INSTALL_LIB` return stay in the bash 3.2 subset; the script stays shellcheck-clean (`-S warning`).
- Commits: one per task, message body ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- `tests/test_version.py` is off-limits: the user is changing it on another branch. Its `b"\x7fELF"` dummy never goes through the arch check, so it needs no migration.
- `rig/session.py` stays unchanged: `EXPECTED_SYS_CLK_KHZ.get(entry.dut)` already skips the clock check for duts without an entry (the STM32s).
- Baseline on `master`: 858 passed, 2 skipped, 1 failed. The failure, `tests/test_version.py::test_describe_uses_git_describe_when_present` (`git tag` exits 128 in a temp repo), is pre-existing and is fixed on another branch. It stays out of scope: never "fix" it here.

## Review Focus

1. A `backend = "fake"` rig in `--dry-run`: there is no openocd behind it. The dry-run must say so and run no openocd (Task 7).
2. `--elf` pointing to a RISC-V ELF without `--arch riscv`: the band is skipped because of the ELF's real architecture, not the flag (Task 6).
3. `rig-not-halted` appearing inside an openocd error that quotes the Tcl source (rc ≠ 0, not at line start): this must fall through to rp2040, not raise the halt error (Task 3).
4. An ELF shorter than 20 bytes, an empty file, or today's 4-byte `b"\x7fELF"` test dummy must raise `ElfError` "not an ELF", not `struct.error` (Task 1).
5. `openocd_target` set on an RP2040 rig: the override applies only to the rig's own dut. The rp2350 attempt keeps `target/rp2350.cfg` (Task 3).

---

### Task 1: Target table and ELF architecture

**Files:**
- Create: `rig/targets.py`, `rig/elf.py`, `tests/_elf.py`, `tests/test_targets.py`, `tests/test_elf.py`

**Interfaces:**
- Produces:
  - `rig/targets.py`: no imports from `rig`.
    - `DEFAULT_INTERFACE = "interface/cmsis-dap.cfg"`, `DETECT_ORDER = ("rp2350", "rp2040")`.
    - `@dataclass(frozen=True) class Target` with fields:
      - `dut: str`
      - `cfg: str`
      - `arches: tuple[str, ...]`
      - `cores: tuple[str, ...]`
      - `khz: int | None`
      - `before: tuple[str, ...]`
      - `after: tuple[str, ...]`
      - `recipe: str` ("plain" or "rp2350")
      - `core_required: bool`
    - `TARGETS: dict[str, Target]`
    - `resolve_target(name: str) -> Target`
    - `core_owner(core: str) -> str | None`
  - `rig/elf.py`:
    - `class ElfError(ValueError)`
    - `elf_arch(path: pathlib.Path) -> str`, returning "arm" or "riscv"
    - `require_arch(path: pathlib.Path, target: Target) -> str`, which returns the arch or raises `ElfError` with the global message
  - `tests/_elf.py`:
    - `elf_header(arch: str = "arm") -> bytes`: 52-byte ELF32 little-endian, ET_EXEC, `e_machine` 40/243, `e_ehsize` 52, struct `"<16sHHIIIIIHHHHHH"`
    - `write_elf(path: pathlib.Path, arch: str = "arm", tail: bytes = b"") -> pathlib.Path`

- [ ] **Step 1: Write the failing tests**

`tests/test_targets.py`:
```python
from rig.targets import DETECT_ORDER, TARGETS, core_owner, resolve_target

def test_table_rows():
    assert TARGETS["rp2040"].cfg == "target/rp2040.cfg" and TARGETS["rp2040"].khz == 5000
    assert TARGETS["rp2040"].before == () and TARGETS["rp2040"].after == ()
    assert TARGETS["rp2350"].arches == ("arm", "riscv") and TARGETS["rp2350"].recipe == "rp2350"
    assert TARGETS["rp2350"].before == ("set USE_CORE {cm0 cm1 rv0 rv1}",)
    for dut, core in (("stm32f4x", "Cortex-M4"), ("stm32f7x", "Cortex-M7")):
        t = TARGETS[dut]
        assert t.khz is None and t.core_required and t.arches == ("arm",) and t.cores == (core,)
        assert t.after == (f"{dut}.cpu configure -event examine-end "
                           "{ mmw 0xE0042004 0 0x7; mmw 0xE0042008 0x1800 0 }",)
    assert DETECT_ORDER == ("rp2350", "rp2040")

def test_core_owner():
    assert core_owner("Cortex-M7") == "stm32f7x" and core_owner("Cortex-M0+") == "rp2040"
    assert core_owner("Cortex-M33") == "rp2350" and core_owner("Cortex-M3") is None

def test_unknown_name_keeps_todays_recipe():
    t = resolve_target("nrf52")
    assert (t.cfg, t.khz, t.before, t.after, t.recipe, t.arches) == (
        "target/nrf52.cfg", 5000, (), (), "plain", ())
    assert resolve_target("rp2350") is TARGETS["rp2350"]
```

`tests/test_elf.py`: `elf_arch` returns "arm" for `write_elf(p)` and "riscv" for `write_elf(p, "riscv")`. `ElfError` matching `"not an ELF"` for `b"\x7fELF"`, `b""`, and `b"MZ" + bytes(60)`. `ElfError` matching `"64-bit"` for EI_CLASS=2, `"big-endian"` for EI_DATA=2, and `"e_machine 62"` for machine 62 (build these by patching `elf_header()` bytes 4, 5 and 18:20). `require_arch(riscv_elf, TARGETS["rp2040"])` raises with exactly `"elf is riscv, rp2040 runs arm only"`. `require_arch(riscv_elf, TARGETS["rp2350"]) == "riscv"`.

- [ ] **Step 2: Run them and see them fail**

Run: `uv run pytest tests/test_targets.py tests/test_elf.py -q`. Expected: collection errors (modules missing).

- [ ] **Step 3: Implement `rig/targets.py` and `rig/elf.py`**

`resolve_target` returns the table row, or for any other name `Target(name, f"target/{name}.cfg", (), (), 5000, (), (), "plain", False)`. `core_owner` builds the map from `TARGETS[*].cores`. `elf_arch` reads at most 20 bytes. A module docstring in `targets.py` says why the table has its own module: the import cycle `registry → flash → backends → registry` (spec §5.1).

- [ ] **Step 4: Run them and see them pass**

Run: `uv run pytest tests/test_targets.py tests/test_elf.py -q`. Expected: all pass.

- [ ] **Step 5: Commit** (`feat: target table and ELF architecture reader`)

---

### Task 2: Registry: known duts, interface and target cfg per rig

**Files:**
- Modify: `rig/registry.py` (`RigEntry`, `_entry`), `deploy/rigs.toml.example`
- Test: `tests/test_registry.py`

**Interfaces:**
- Consumes: `rig.targets.TARGETS`, `DEFAULT_INTERFACE`.
- Produces: `RigEntry` gains two fields, appended last so positional constructions keep working:
  - `openocd_interface: str = DEFAULT_INTERFACE`
  - `openocd_target: str | None = None`, where None means the dut's cfg

- [ ] **Step 1: Write the failing tests**
  - `test_new_keys_default`: parsing `GOOD` gives `openocd_interface == "interface/cmsis-dap.cfg"` and `openocd_target is None`.
  - `test_new_keys_override`: `openocd_interface = "interface/stlink.cfg"` and `openocd_target = "target/stm32f4x.cfg"` come through.
  - `test_empty_openocd_keys_raise` (parametrized over both keys, value `""`): `RegistryError` naming the rig and the key.
  - `test_unknown_dut_raises`: `dut = "nrf52"` gives `RegistryError` whose message contains `nrf52` and `stm32f7x`, the known list.
  - Extend `test_example_registry_parses_without_bands`: the example also has no `stm32` table (the STM32 entry stays commented out) and contains the text `openocd_interface`.

- [ ] **Step 2: Run them and see them fail.** Run: `uv run pytest tests/test_registry.py -q`.

- [ ] **Step 3: Implement**
  - Validate in `_entry` only, which is the public entry.
  - `deploy/rigs.toml.example`: the header comment lists the duts `rp2040, rp2350, stm32f4x, stm32f7x` and the two new keys with defaults. Below the four rigs, add a commented-out Nucleo-F446RE entry with `openocd_interface = "interface/stlink.cfg"`, marked "not runnable through rigd yet: no ST-Link health check or UART lookup (design §8)".

- [ ] **Step 4: Run `uv run pytest -q`.** Expected: no new failures. Any fixture registry with a dut outside the table must be updated; the spool-level `dut="nrf52"` in `test_daemon.py` is not a registry and stays.

- [ ] **Step 5: Commit** (`feat: registry knows the duts, openocd interface and target cfg per rig`)

---

### Task 3: flash.py: recipes per target, identification, flasher from the registry

**Files:**
- Modify: `rig/flash.py` (everything except `_run`, `_pause`, `FlashTimeout`, the constants), `rig/hw.py:41-45`
- Test: `tests/test_flash.py`, `tests/test_hw.py`

**Interfaces:**
- Consumes: Task 1's `Target`, `TARGETS`, `DETECT_ORDER`, `DEFAULT_INTERFACE`, `core_owner`, `resolve_target`, plus Task 2's `RigEntry` fields.
- Produces (removes `flash.TARGETS` and `DEFAULT_ADAPTER_KHZ`):
  - Constants: `RP2350_SELECT`, `RP2350_HALT_GUARD`, `RP2350_ACTIVE_ECHO` (the exact global strings), and `RP_CANDIDATES = tuple(TARGETS[d] for d in DETECT_ORDER)`.
  - `openocd_cmd(probe_serial: str, target: Target, commands: list[str], interface: str = DEFAULT_INTERFACE, khz: int | None = None) -> list[str]`. The order is `-f interface`, `-c adapter serial`, `-c` for each `before`, `-f cfg`, `-c adapter speed` (only if `khz or target.khz`), `-c` for each `after`, `-c` for each command.
  - `detect_cmds(probe_serial: str, candidates: tuple[Target, ...], interface: str = DEFAULT_INTERFACE, khz: int | None = None) -> list[list[str]]`
  - `program_cmd(elf: pathlib.Path, probe_serial: str, target: Target, interface: str = DEFAULT_INTERFACE, khz: int | None = None, verify: bool = True, reset: bool = True) -> list[str]`
  - `detect_chip(probe_serial: str, candidates: tuple[Target, ...] = RP_CANDIDATES, log=None, interface: str = DEFAULT_INTERFACE, khz: int | None = None, budget_s: float = OPENOCD_MAX_S, pump: Pump | None = None) -> str`, which returns a dut.
  - `program(elf: pathlib.Path, probe_serial: str, target: Target, retries: int = 2, log=None, interface: str = DEFAULT_INTERFACE, khz: int | None = None, verify: bool = True, reset: bool = True, budget_s: float = OPENOCD_MAX_S, pump: Pump | None = None) -> None`
  - `config_check(cmd: list[str], budget_s: float = 10.0) -> tuple[int, str]`: `_run(cmd, budget_s, None, "config check", 1, 1)`.
  - `class OpenocdFlasher`:
    - `__init__(self, probe_serial: str, target: Target, candidates: tuple[Target, ...], interface: str = DEFAULT_INTERFACE, log=None)`
    - `@classmethod from_entry(cls, entry: RigEntry, log=None)`
    - `detect(budget_s, pump) -> str`
    - `program(elf, budget_s, pump) -> None`
    - `detect_cmds() -> list[list[str]]`
    - `program_cmd(elf) -> list[str]`
    - `config_check_cmds() -> list[list[str]]`: one per candidate, built as `openocd_cmd(..., ["shutdown"])`.

Recipe commands (one `-c` each):

| recipe | detect | program |
|---|---|---|
| plain | `init; reset halt; shutdown` (one `-c`, as today) | `program {<elf>} [verify ][reset ]exit` (as today) |
| rp2350 | `init`, SELECT, `reset halt`, HALT_GUARD, ACTIVE_ECHO, `shutdown` | `init`, SELECT, `program {<elf>}[ verify]`, then if reset: `poll off`, `catch {reset run}`; always `shutdown` |

`from_entry`:
- The own target is `dataclasses.replace(TARGETS[entry.dut], cfg=entry.openocd_target)` when the override is set.
- Candidates for RP duts are `DETECT_ORDER`, with the own row swapped in for its dut.
- Candidates for every other dut are `(own,)`.

Detect, per candidate, after `_run`:
1. If the output matches `^rig-not-halted (\S+)` (multiline), raise `FlashError(f"{dut} answered but {core} did not halt:\n{out}")`, with no further candidates.
2. If rc == 0, identify:
   - Parse `\] (\S+) r\d+p\d+ processor detected`.
   - If a core name is found, return its owner via `core_owner`, or raise `FlashError` naming the unknown core.
   - With no core line, raise if `target.core_required`, else return `target.dut`.
   - Log `chip detected: <dut> (<core>)`. For recipe rp2350, log `chip detected: rp2350 (RISC-V|Arm, old image halted)` from `^rig-active-core (\S+)`: `.rv` means RISC-V.
3. Otherwise log `  <dut> does not answer` as today. The final error text stays as today.

- [ ] **Step 1: Write the failing tests** in `tests/test_flash.py`. Adapt the existing tests to the new signatures; the budget/pump tests change only their call lines. New tests, each with the full expected argv list (`"openocd"` comes from the `popen` fixture):
  - `test_rp2040_argv_is_todays`: candidates RP, script `[(1, "Failed to connect multidrop", 0), (0, "Info : [rp2040.core0] Cortex-M0+ r0p1 processor detected", 0)]`. Then `program(elf, "E664", TARGETS["rp2040"])`. Assert both argvs equal the Global-Constraints lists exactly.
  - `test_rp2350_detect_argv`: the argv equals `["openocd", "-f", "interface/cmsis-dap.cfg", "-c", "adapter serial E664", "-c", "set USE_CORE {cm0 cm1 rv0 rv1}", "-f", "target/rp2350.cfg", "-c", "adapter speed 5000", "-c", "init", "-c", F.RP2350_SELECT, "-c", "reset halt", "-c", F.RP2350_HALT_GUARD, "-c", F.RP2350_ACTIVE_ECHO, "-c", "shutdown"]`. Also assert the three constants equal the global strings.
  - `test_rp2350_detect_logs_the_architecture` (caplog): `"rig-active-core rp2350.rv0\n"` logs `chip detected: rp2350 (RISC-V, old image halted)`; `"Info : [rp2350.cm0] Cortex-M33 r1p0 processor detected\nrig-active-core rp2350.cm0\n"` logs `(Arm, old image halted)`.
  - `test_not_halted_raises_without_trying_rp2040`: script `[(1, "rig-not-halted rp2350.rv0\n", 0)]` raises `FlashError` matching `rp2350 answered but rp2350.rv0 did not halt`, and `len(popen.procs) == 1`.
  - `test_marker_counts_only_at_line_start` (Review Focus 3): script `[(1, 'Error: in procedure ... {echo "rig-not-halted [target current]"; shutdown error}', 0), (0, "Info : [rp2040.core0] Cortex-M0+ r0p1 processor detected", 0)]` returns `"rp2040"`.
  - `test_rp2350_program_sequence`: the argv tail after the prefix is `"-c", "init", "-c", F.RP2350_SELECT, "-c", f"program {{{elf}}} verify", "-c", "poll off", "-c", "catch {reset run}", "-c", "shutdown"`.
  - `test_rp2350_program_without_verify_and_reset_stays_halted`: the tail is `init`, SELECT, `program {<elf>}`, `shutdown`, with no `poll off` and no `reset`.
  - `test_stm32_argv`: `OpenocdFlasher.from_entry` for an `stm32f4x` entry with `openocd_interface="interface/stlink.cfg"`, probe `066DFF`. `detect_cmds()` gives `[["openocd", "-f", "interface/stlink.cfg", "-c", "adapter serial 066DFF", "-f", "target/stm32f4x.cfg", "-c", F4_OVERRIDE, "-c", "init; reset halt; shutdown"]]`. `program_cmd(elf)` gives the same prefix plus `"-c", f"program {{{elf}}} verify reset exit"`. Assert no element starts with `adapter speed`.
  - `test_core_name_identifies_the_family`: an F4 candidate with output `"Info : [stm32f4x.cpu] Cortex-M7 r1p0 processor detected"` returns `"stm32f7x"`.
  - `test_unknown_core_raises`: `Cortex-M3 r2p1` raises `FlashError` matching `Cortex-M3`.
  - `test_stm32_without_core_line_raises`: rc 0 with output `"ok"` raises `FlashError`.
  - `test_from_entry_override_only_for_own_dut` (Review Focus 5): an rp2040 entry with `openocd_target="target/my-rp2040.cfg"`. `detect_cmds()` holds two argvs: the first contains `target/rp2350.cfg`, the second `target/my-rp2040.cfg`. The flasher's own target cfg is `target/my-rp2040.cfg`.
  - `test_unknown_target_name_gets_todays_argv`: `program(elf, "E664", resolve_target("nrf52"))` gives `[..., "-f", "target/nrf52.cfg", "-c", "adapter speed 5000", "-c", f"program {{{elf}}} verify reset exit"]`.
  - `test_config_check_cmds`: an rp2040 entry gives two argvs ending `"-c", "shutdown"`, and none contains `init`.
  - `tests/test_hw.py`: `Ppk2Backend().flasher(entry)` for an entry with `openocd_interface="interface/stlink.cfg"` carries that interface in its `program_cmd`.

- [ ] **Step 2: Run them and see them fail.** Run: `uv run pytest tests/test_flash.py tests/test_hw.py -q`.

- [ ] **Step 3: Implement** `rig/flash.py` per the Interfaces block. Update the module docstring: the probe is no longer only the Debug Probe, and the per-target recipe lives here (spec §5.2 to §5.4). `hw.py` calls `OpenocdFlasher.from_entry(entry, log=logging.getLogger("rig-run.flash"))`. Keep the hand tool working with the smallest call-site change: `--khz` default None, `detect_chip(serial, RP_CANDIDATES, log, khz=args.khz)`, then `program(elf, serial, resolve_target(target), args.retries, log, khz=args.khz, verify=..., reset=...)`. Task 5 adds the rest. Delete `test_hand_tool_positional_signatures_still_work`: it pins the old positional signatures, which this task replaces on purpose.

- [ ] **Step 4: Run `uv run pytest -q`.** Expected: no new failures. Run `git diff master -- rig/flash.py`; the `_run`, `_pause` and `FlashTimeout` hunks must be empty.

- [ ] **Step 5: Commit** (`feat: openocd recipe per target: RP2350 both architectures, STM32F4/F7`)

---

### Task 4: ELF architecture at submit, `arch` in meta.toml

**Files:**
- Modify: `rig/manifest.py` (`validate_bundle`), `rig/run.py` (`_preflight`)
- Test: `tests/test_manifest.py`, `tests/test_e2e_fake.py`; migrate fixtures in the tests that now fail

**Interfaces:**
- Consumes: `require_arch`, `elf_arch`, `ElfError` (Task 1); `TARGETS`; `tests/_elf.write_elf`.
- Produces: `meta.toml` key `arch` ("arm" or "riscv").

- [ ] **Step 1: Write the failing tests**
  - `test_manifest.py::test_riscv_elf_refused_on_rp2040`: a bundle with dut rp2040, a registry with an rp2040 rig and a RISC-V ELF give `ManifestError` with exactly `elf is riscv, rp2040 runs arm only`.
  - `test_riscv_elf_accepted_on_rp2350`.
  - `test_non_elf_refused`: a 4-byte `b"\x7fELF"` gives `ManifestError` matching `not an ELF`.
  - `test_e2e_fake.py`: an existing passing fake job's `meta.toml` has `arch == "arm"`. Add one fake job with a RISC-V ELF on an rp2350 rig and assert `arch == "riscv"`.

- [ ] **Step 2: Run them and see them fail.**

- [ ] **Step 3: Implement**
  - `validate_bundle` calls `require_arch(p, TARGETS[m.dut])` after the dut check and converts `ElfError` to `ManifestError(str(e))`.
  - `_preflight` keeps its `meta.update(elf=..., git_sha=..., ...)` exactly where it is, so a job that fails later in preflight still records them. Add `self.meta["arch"] = elf_arch(self.elf)` right after `self.elf = elf_path(...)`.
  - No re-check against the dut in rig-run (submit validated it). An `ElfError` there fails the job through `run()`'s catch-all like any preflight error; no extra handling.

- [ ] **Step 4: Run `uv run pytest -q`.** Every fixture that now fails because its dummy ELF is `b"\x7fELF"` (or similar) switches to `tests._elf.write_elf`/`elf_header`. Tests that compare bytes (`test_ctl.py::test_selftest_default_elf_is_per_dut`) use `elf_header() + b"2"`-style payloads. Fixtures that still pass stay unchanged. Expected: no new failures.

- [ ] **Step 5: Commit** (`feat: ELF architecture checked at submit, recorded in meta.toml`)

---

### Task 5: Hand tool `flash.py`

**Files:**
- Modify: `flash.py` (root)
- Test: `tests/test_hand_tools.py` (the `--help` test stays green)

**Interfaces:**
- Consumes: `resolve_target`, `TARGETS`, `DETECT_ORDER`, `DEFAULT_INTERFACE`, `require_arch`, `ElfError`, `RP_CANDIDATES`, the new `detect_chip`/`program` signatures.

- [ ] **Step 1: Write the failing test** `test_flash_tool_refuses_wrong_arch(tmp_path, monkeypatch)`. Run `flash.main()` with argv `[rv_elf, "--target", "rp2040", "--probe-serial", "E664"]`, with `devices.warn_if_pico_usb_connected` → None, `devices.find_probe_uart` raising `DeviceNotFound`, and `rig.flash.program` replaced by a recorder. Expect exit code 2, the program recorder not called, and the error log containing `elf is riscv, rp2040 runs arm only`. Add `test_flash_tool_unknown_target_skips_arch_check`: `--target nrf52` with a RISC-V ELF calls program with `resolve_target("nrf52")`.

- [ ] **Step 2: Run it and see it fail.**

- [ ] **Step 3: Implement.**
  - New `--interface` (default `DEFAULT_INTERFACE`).
  - `--khz` default None, help: "default: the target's speed (RP 5000 kHz, STM32: the cfg's)".
  - `--target` help: "auto, a known dut (rp2040, rp2350, stm32f4x, stm32f7x), or any openocd target script name without .cfg".
  - Flow: with `auto`, `detect_chip(serial, RP_CANDIDATES, log, args.interface, args.khz)`, then `TARGETS[dut]`; otherwise `resolve_target`. For a table dut, `require_arch` → on `ElfError` log the error and return 2. For an unknown name, log "unknown target <name>: today's recipe, ELF architecture not checked". Then `program(...)`.
  - The module docstring mentions ST-Link (`--interface interface/stlink.cfg --probe-serial <iSerial>`, since auto-pick finds only Debug Probes).

- [ ] **Step 4: Run them and see them pass** (`uv run pytest tests/test_hand_tools.py -q`).

- [ ] **Step 5: Commit** (`feat: hand tool flash.py: interface, ELF arch check, STM32 targets`)

---

### Task 6: `rigctl selftest --arch`, band only for Arm

**Files:**
- Modify: `rig/ctl.py` (`default_selftest_elf`, `cmd_selftest`, `build_parser`), `rig/selftest.py` (`check_selftest_runs`)
- Test: `tests/test_ctl.py`, `tests/test_selftest.py`

**Interfaces:**
- Produces:
  - `default_selftest_elf(dut: str, build_dir: pathlib.Path | None = None, arch: str = "arm") -> tuple[pathlib.Path | None, list[pathlib.Path]]`
  - `check_selftest_runs(per_job_e_uJ: list[float], entry: RigEntry, arch: str = "arm") -> list[str]`

- [ ] **Step 1: Write the failing tests**
  - `test_selftest.py::test_band_is_for_arm_runs_only`: `check_selftest_runs([250.0]*3, BAND, arch="riscv") == []`, and the spread check still fires for RISC-V (`[100.0, 150.0]`, `arch="riscv"`, non-empty).
  - `test_ctl.py::test_selftest_arch_riscv_picks_its_elf`: with `rig_selftest-rp2350-riscv.elf` (a RISC-V header), `--arch riscv --runs 1` submits a job whose `rig_selftest.elf` equals those bytes.
  - `test_selftest_arch_riscv_refused_on_rp2040`: exit 2, stderr contains `rp2040 runs arm only`.
  - `test_selftest_riscv_elf_skips_band` (Review Focus 2): `--elf <riscv elf>` without `--arch` on a rig with a band that the fake energy misses passes, and the output contains `registry band is for Arm runs`.

- [ ] **Step 2: Run them and see them fail.**

- [ ] **Step 3: Implement.**
  - `--arch {arm,riscv}`, default arm. It only picks the default ELF.
  - Refuse `--arch` values outside `TARGETS[entry.dut].arches` (exit 2) before the ELF lookup.
  - After the ELF is chosen, `arch = elf_arch(elf)`; an `ElfError` prints `selftest elf: <msg>` and exits 2.
  - Pass `arch` to `check_selftest_runs`. For RISC-V, print `signal 7 e_high median <x> uJ (RISC-V: registry band is for Arm runs, not checked)`.
  - Parser help: `default: rig_selftest-<dut>.elf (arm) or rig_selftest-<dut>-riscv.elf in <dir>`. Update the `DEFAULT_SELFTEST_DIR` comment.

- [ ] **Step 4: Run them and see them pass** (`uv run pytest tests/test_ctl.py tests/test_selftest.py -q`).

- [ ] **Step 5: Commit** (`feat: rigctl selftest --arch; the registry band applies to Arm runs`)

---

### Task 7: `rigctl selftest --dry-run`

**Files:**
- Modify: `rig/ctl.py`
- Test: `tests/test_ctl.py`

**Interfaces:**
- Consumes: `OpenocdFlasher.from_entry`, `.detect_cmds()`, `.program_cmd(elf)`, `.config_check_cmds()`, `flash.config_check`, `write_selftest_bundle`, `validate_bundle`, `elf_arch`.

Behaviour (spec §5.7):
- Never touches the spool.
- Prints the ELF and stamp, then runs four checks: `bundle`, `detect argv`, `program argv` and `openocd config`. Each prints `ok` or `FAIL: <reason>`.
- The bundle is built in a `tempfile.TemporaryDirectory()`, staged with `write_selftest_bundle`, and checked with `validate_bundle` against the loaded registry.
- argvs are printed with `shlex.join`. The program argv uses the ELF path the job would see: `<job dir>/rig_selftest.elf`, printed with the placeholder `<job>/rig_selftest.elf`.
- One `config_check` per `config_check_cmds()`. A failure prints the last 5 output lines.
- A `FlashError` (e.g. openocd not in PATH) or `FlashTimeout` counts as a failed check, not a traceback.
- A `backend = "fake"` rig prints `openocd: skipped, backend fake` and runs no openocd.
- Exit codes: 0 if every check passed; 1 if any failed; 2 for the usage errors that already return 2 (unknown rig, ELF missing).
- Help text: "check ELF, bundle, openocd argv and config on this host; submits nothing".

- [ ] **Step 1: Write the failing tests** (monkeypatch `ctl.flash.config_check` or `rig.flash.subprocess.Popen` with the `FakePopen` from `test_flash.py`; pick one and say why in the test docstring):
  - `test_dry_run_submits_nothing_and_prints_both_argv`: rig-f (rp2350), config check rc 0. Exit 0; the queue is empty; stdout contains `set USE_CORE {cm0 cm1 rv0 rv1}`, `catch {reset run}` and `openocd config` with `ok`.
  - `test_dry_run_config_failure_exits_1`: rc 1, output `Can't find target/rp2350.cfg`. Exit 1, and stdout contains `Can't find`.
  - `test_dry_run_openocd_missing_is_a_failed_check`: `openocd_bin` raises `FlashError("openocd not in PATH")`. Exit 1, and stdout contains it.
  - `test_dry_run_fake_backend_runs_no_openocd` (Review Focus 1): a fake-backend rig, `config_check` replaced by a recorder. Exit 0, the recorder is never called, and stdout contains `backend fake`.
  - `test_dry_run_reports_a_refused_bundle`: `--elf` RISC-V on an rp2040 rig. Exit 1, and the bundle line has `FAIL: elf is riscv, rp2040 runs arm only`.

- [ ] **Step 2: Run them and see them fail.**

- [ ] **Step 3: Implement** in `cmd_selftest`. Branch to a helper `_selftest_dry_run(entry, reg, elf) -> int` right after the ELF is resolved.

- [ ] **Step 4: Run them and see them pass.** Run: `uv run pytest tests/test_ctl.py -q`.

- [ ] **Step 5: Commit** (`feat: rigctl selftest --dry-run`)

**Checkpoint after Task 7 (controller, before Task 8).** This is the workstation dry-run from Task 12, run early because it is the first contact with the fork's openocd and the cheapest test of the `USE_CORE` prefix and the STM32-free RP argv.
- Copy the branch to a temporary directory on the workstation.
- Run `rigctl selftest <rig> --dry-run` for rig-a..rig-d with the installed Arm ELFs via `--elf`.
- Use one plain command per ssh call (no `;`, `&`, `>` or backticks, which auto mode hard-denies).
- If a step is blocked, stop and ask the user. A failed config check there sends the fix back into Task 3 before anything else is built on it.

---

### Task 8: Firmware: `rig_marker` on Hazard3 RISC-V

**Files:**
- Modify: `firmware/rig_marker/rig_hw_pico.c`, `firmware/CMakeLists.txt` (comment only)
- Test: `tests/test_rig_marker_host.py` stays green; compile checks below

- [ ] **Step 1: Edit `rig_hw_pico.c`.**
  - Under `#if defined(__riscv)`, no PPB address appears at all. `rig_hw_init` calls `riscv_cycle_counter_init()`, which runs `__asm volatile ("csrci 0x320, 1")` (mcountinhibit.CY) and leaves `g_dwt = 0`, so the banner says `dwt_cyccnt=no`.
  - Under `#else`, the DWT macros and `dwt_probe()` stay unchanged.
  - Comment the why: Hazard3 has no PPB, and any load or store to `0xE000xxxx` bus-faults. `PICO_RP2350` is defined for both platforms, hence `__riscv`. The bootrom leaves `mcycle` inhibited.
  - `rig_hw_chip_name` stays `rp2350` for both.

- [ ] **Step 2: Edit `firmware/CMakeLists.txt`.** Comment: RISC-V builds take `-DPICO_PLATFORM=rp2350-riscv -DPICO_BOARD=pico2` in a separate build directory (switching platform inside one is a CMake FATAL_ERROR). Toolchain: `-DPICO_TOOLCHAIN_PATH=<dir> -DPICO_GCC_TRIPLE=riscv32-pico-elf`.

- [ ] **Step 3: Compile and inspect.** `$SP` = `/private/tmp/claude-502/s/368190572634/scratchpad`, which holds the toolchain unpacked by the controller. Run with build dirs under `$SP`:
  - `cmake -S firmware -B $SP/fw-riscv -G Ninja -DPICO_SDK_PATH=$HOME/work/pico-sdk -DPICO_PLATFORM=rp2350-riscv -DPICO_BOARD=pico2 -DPICO_TOOLCHAIN_PATH=$SP/riscv-toolchain/bin -DPICO_GCC_TRIPLE=riscv32-pico-elf`, then `cmake --build $SP/fw-riscv --target rig_selftest`.
  - The same for `-DPICO_BOARD=pico2` (Arm) into `$SP/fw-rp2350`, and `-DPICO_BOARD=pico` into `$SP/fw-rp2040`, with the local arm toolchain.
  - Write `$SP/riscv-toolchain/bin/riscv32-pico-elf-objdump -d --no-show-raw-insn $SP/fw-riscv/rig_selftest.elf` to `$SP/fw-riscv/dis.txt`. Then:
    - `grep -c "csrci.*mcountinhibit\|csrci.*0x320" $SP/fw-riscv/dis.txt` must print ≥ 1. Search the whole disassembly: the helper may not be inlined into `rig_hw_init`.
    - `grep -ci "0xe0001\|0xe000e" $SP/fw-riscv/dis.txt` must print 0. That means no PPB address in any `lui`/immediate operand; raw encodings are hidden by `--no-show-raw-insn`.
    - For contrast, the same grep on the Arm ELF's `arm-none-eabi-objdump -d --no-show-raw-insn` literal pool is not needed: Arm keeps DWT on purpose.
  - `uv run python -I -c "import sys; from rig.elf import elf_arch; import pathlib; print(elf_arch(pathlib.Path(sys.argv[1])))" $SP/fw-riscv/rig_selftest.elf` prints `riscv`; on `$SP/fw-rp2350/rig_selftest.elf` it prints `arm`. This also proves `elf_arch` on real ELFs.

- [ ] **Step 4: Run `uv run pytest tests/test_rig_marker_host.py -q`.** Expected: pass.

- [ ] **Step 5: Commit** (`feat: rig_marker on RP2350 RISC-V: mcycle instead of DWT`)

---

### Task 9: install.sh builds the RISC-V selftest ELF; README toolchain row

**Files:**
- Modify: `deploy/install.sh` (new lib function above the `RIG_INSTALL_LIB` return, and the "selftest firmware" step), `README.md` (toolchain table)
- Test: `tests/test_install.py`

**Interfaces:**
- Produces: `riscv_toolchain SEARCH_PATH`, where SEARCH_PATH is colon-separated.
  - Prints `<triple> <dir>` for the first triple, in pico-sdk order (`riscv32-pico-elf riscv32-unknown-elf riscv32-corev-elf riscv-none-elf`, outer loop), and the first dir (inner loop) with an executable `<dir>/<triple>-gcc`.
  - Prints nothing and returns 1 if none is found. Empty path entries are skipped.

- [ ] **Step 1: Write the failing tests** using `lib()` from `test_install.py`:
  - `test_riscv_toolchain_prefers_the_sdk_order(tmp_path)`: `a/riscv-none-elf-gcc` and `b/riscv32-pico-elf-gcc` are both executable; search `"::a:b"` gives `riscv32-pico-elf <b>`.
  - `test_riscv_toolchain_skips_non_executables`: a non-executable `riscv32-pico-elf-gcc` in `a` and an executable `riscv32-unknown-elf-gcc` in `b` give `riscv32-unknown-elf <b>`.
  - `test_riscv_toolchain_none`: an empty dir prints nothing and returns 1.
  - `test_riscv_build_cannot_abort_the_install`: a text pin, because `install.sh` runs under `set -euo pipefail` and the lib tests never run the main body. The script contains `if rv=$(riscv_toolchain "` (the guarded call), and the login-PATH lookup line ends in `|| true)`. A bare `x=$(riscv_toolchain …)` would kill the install on every host without the toolchain.
  - Extend `test_script_order_gate_migrations_config_check_restart` only if the new code adds an ordering constraint; it must not.

- [ ] **Step 2: Run them and see them fail.** Run: `uv run pytest tests/test_install.py -q`.

- [ ] **Step 3: Implement.**
  - Function comment: why the lookup is needed (spec §5.8: install.sh runs under sudo; `as_admin` is not a login shell, so neither the admin's PATH nor their `PICO_TOOLCHAIN_PATH` reaches cmake).
  - Search path: the admin's login-shell PATH, obtained the way `UV` is (`ADMIN_PATH=$(sudo -u "$ADMIN" -i bash -lc 'printf %s "$PATH"' 2>/dev/null || true)`), plus `$ADMIN_HOME/.local/opt/riscv-toolchain/bin`.
  - Inside the existing toolchain branch, after the Arm loop: `if rv=$(riscv_toolchain "$ADMIN_PATH:$ADMIN_HOME/.local/opt/riscv-toolchain/bin"); then … else <warn>; fi`. The triple is `${rv%% *}` and the dir is `${rv#* }`.
  - If found: configure `$DEST/firmware/build-rp2350-riscv` with `-DPICO_PLATFORM=rp2350-riscv -DPICO_BOARD=pico2 -DPICO_TOOLCHAIN_PATH=<dir> -DPICO_GCC_TRIPLE=<triple>` and build `rig_selftest`. Wrap configure and build in one `if as_admin cmake … && as_admin cmake --build …; then`. On success, install the ELF as `firmware/build/rig_selftest-rp2350-riscv.elf` with the same stamp and print the same echo line.
  - A failed RISC-V build only warns (`WARNING: RISC-V selftest build failed: rig_selftest-rp2350-riscv.elf not rebuilt`). The optional ELF must not stop the install, and with it the Arm rigs.
  - Not found: warn `WARNING: no RISC-V toolchain (riscv32-pico-elf-gcc, ... on the admin's PATH or in $ADMIN_HOME/.local/opt/riscv-toolchain/bin): rig_selftest-rp2350-riscv.elf not rebuilt`.
  - Update the step comment (one ELF per DUT and architecture).
  - README toolchain table row: `riscv-toolchain-16` from `raspberrypi/pico-sdk-tools` release `v2.3.1-0`, unpacked to `~/.local/opt/riscv-toolchain`, triple `riscv32-pico-elf`. It is needed only for the RISC-V selftest ELF; pico-sdk ≥ 2.3.0 finds the triple itself.

- [ ] **Step 4: Run `uv run pytest tests/test_install.py -q`** (it includes `bash -n` and shellcheck when installed). Expected: pass, skips as before.

- [ ] **Step 5: Commit** (`feat: install.sh builds the RISC-V selftest elf when a RISC-V toolchain is found`)

---

### Task 10: WIRING.md §8 STM32 (prepared, not commissioned)

**Files:**
- Modify: `WIRING.md` (new §8, plus one line in the intro that §8 is STM32 and untested)

Source: the research file, sections "Topic: stm32-boards" (claims with verdicts, "Verifier: missed", "Researcher recommendation") and "Topic: openocd-stm32" for SWD/probe facts. Use only claims marked confirmed, and apply every verifier correction. Corrections already known to apply:
- R47 is on nINT/REFCLKO, not nRST.
- LD1 on Nucleo-144 is buffered by U7, so PB0 sees only about 16 µA.
- VBAT on the Discovery runs through the unfitted R26.
- `reset_config none` is not needed.
- The PORRSTF acceptance check only works with a power cycle between program and measurement.

Content: spec §5.9, both layers, in this order:
1. Board-independent checklist.
2. Nucleo-64 (MB1136; F401RE/F411RE/F446RE) table.
3. Nucleo-144 (MB1137; F746ZG/F767ZI) table, with the re-check note for other models.
4. One line on the Discovery F4.

Every board fact carries its source (document and section/page as the research file gives it). Header line: "Prepared from documents, not yet wired or measured; check against your board's user manual before wiring." Match the tone and checkbox style of §0–§7. D0..D3 are PC6..PC9 (CN10-4/-19/-2/-1) and PD4..PD7 (Zio CN9-8/-6/-4/-2), labelled as a choice ("four consecutive free pins on one port").

- [ ] **Step 1: Write §8.**
- [ ] **Step 2: Self-check.** Every pin, jumper and header named in §8 appears in the research file with verdict confirmed or with its correction; list any that don't in the report instead of keeping them.
- [ ] **Step 3: Commit** (`docs: WIRING.md §8 STM32 checklist (prepared, not commissioned)`)

---

### Task 11: DESIGN.md, INTERFACE.md, README

**Files:**
- Modify: `docs/DESIGN.md` (§3 registry keys + target table; §6 step 3 per-target recipe + halt guard; §9 the hardware checks of spec §9), `INTERFACE.md` (the architecture follows the ELF; `meta.toml` `arch`; RISC-V boot path note from spec §5.2; §7 `mcycle` as the RISC-V cycle source, `dwt_cyccnt=no`), `README.md` (hand tool flags `--interface`/`--target`/`--khz`; `rigctl selftest --arch` and `--dry-run` with the per-rig shell loop `for r in rig-a rig-b rig-c rig-d; do rigctl selftest "$r" --dry-run; done`; STM32 as prepared-only)

- [ ] **Step 1: Write the changes.** Wording is the builder's (spec §10); the facts come from the spec, not from memory.
- [ ] **Step 2: `uv run pytest tests/test_install.py::test_deployed_files_name_no_old_path -q`** (docs are deployed files). Expected: pass.
- [ ] **Step 3: Commit** (`docs: targets, ELF architecture, selftest --arch/--dry-run`)

---

### Task 12: Verification (controller, not a subagent)

- [ ] `uv run pytest -q`: only the pre-existing `test_describe_uses_git_describe_when_present` failure remains.
- [ ] Local dry-run against `deploy/rigs.toml.example`, using a scratchpad `rigd.toml` (spool/log in the scratchpad) and the Task 8 ELFs via `--elf`:
  - rig-a/rig-c pass the bundle and argv checks.
  - rig-a/rig-c fail the openocd config check, because the rp2350 candidate's cfg is missing on Homebrew 0.12.0. That shows the check works.
  - rig-b/rig-d fail it for the same reason.
  - Record the output.
- [ ] Workstation (user-approved 2026-12-28; the toolchain is unpacked into `~/.local/opt/riscv-toolchain` before Task 1):
  - Refresh the temporary copy to the final branch and build the RISC-V selftest ELF there with that toolchain.
  - Repeat the checkpoint's `rigctl selftest <rig> --dry-run` for rig-a..rig-d against the live registry. Installed Arm ELFs come via `--elf`; on rig-b/rig-d, also run `--arch riscv --elf <riscv elf>`.
  - No install, no job. If auto mode blocks a step, stop and ask the user.
- [ ] `/adversarial-review` on `git diff master...HEAD`. Triage every finding; apply no fix without the user's approval.
