import logging
import subprocess
import time

import pytest

from rig import flash as F
from rig.backends import FlashError
from rig.registry import RigEntry
from rig.targets import TARGETS, resolve_target

RP2040, RP2350, STM32F4 = TARGETS["rp2040"], TARGETS["rp2350"], TARGETS["stm32f4x"]
F4_OVERRIDE = ("stm32f4x.cpu configure -event examine-end "
               "{ mmw 0xE0042004 0 0x7; mmw 0xE0042008 0x1800 0 }")
RP2350_PREFIX = ["openocd", "-f", "interface/cmsis-dap.cfg", "-c", "adapter serial E664",
                 "-c", "set USE_CORE {cm0 cm1 rv0 rv1}", "-f", "target/rp2350.cfg",
                 "-c", "adapter speed 5000"]


def entry(dut, **kw):
    return RigEntry(rig_id="rig-x", dut=dut, probe_serial=kw.pop("probe_serial", "E664"),
                    ppk2_serial="K", wiring=1, logic_map={}, **kw)


class FakePopen:
    """Scripted openocd: each process pops (rc, output, run_s) from `script`;
    run_s None = never finishes on its own (hung SWD)."""
    script: list = []
    procs: list = []

    def __init__(self, cmd, stdout=None, stderr=None, text=None):
        assert stdout is subprocess.PIPE and stderr is subprocess.STDOUT and text
        self.cmd = cmd
        self.rc, self.out, run_s = FakePopen.script.pop(0)
        self.t_end = None if run_s is None else time.monotonic() + run_s
        self.killed = False
        self.returncode = None
        FakePopen.procs.append(self)

    def _done(self):
        return self.t_end is not None and time.monotonic() >= self.t_end

    def communicate(self, timeout=None):
        if not self.killed and not self._done():
            if timeout is None:
                raise AssertionError("unbounded wait on a running openocd")
            wait = timeout if self.t_end is None else min(timeout, self.t_end - time.monotonic())
            time.sleep(max(wait, 0.0))
            if not self._done():
                raise subprocess.TimeoutExpired(self.cmd, timeout)
        self.returncode = -9 if self.killed else self.rc
        return self.out, None

    def kill(self):
        self.killed = True


@pytest.fixture
def popen(monkeypatch):
    monkeypatch.setattr(F, "openocd_bin", lambda: "openocd")
    monkeypatch.setattr(F.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(F, "RETRY_PAUSE_S", 0.0)
    FakePopen.script, FakePopen.procs = [], []
    return FakePopen


@pytest.fixture
def elf(tmp_path):
    p = tmp_path / "a.elf"
    p.write_bytes(b"x")
    return p


def test_openocd_cmd_pins_adapter_serial(monkeypatch):
    monkeypatch.setattr(F, "openocd_bin", lambda: "/usr/bin/openocd")
    cmd = F.openocd_cmd("E664", RP2350, ["init; shutdown"])
    assert cmd[:5] == ["/usr/bin/openocd", "-f", "interface/cmsis-dap.cfg",
                       "-c", "adapter serial E664"]
    assert "target/rp2350.cfg" in cmd and "adapter speed 5000" in cmd
    assert cmd[-1] == "init; shutdown"


def test_rp2040_argv_is_todays(popen, elf):
    popen.script = [(1, "Failed to connect multidrop", 0),
                    (0, "Info : [rp2040.core0] Cortex-M0+ r0p1 processor detected", 0),
                    (0, "ok", 0)]
    F.detect_chip("E664", F.RP_CANDIDATES)
    F.program(elf, "E664", RP2040)
    prefix = ["openocd", "-f", "interface/cmsis-dap.cfg", "-c", "adapter serial E664",
              "-f", "target/rp2040.cfg", "-c", "adapter speed 5000"]
    assert popen.procs[1].cmd == prefix + ["-c", "init; reset halt; shutdown"]
    assert popen.procs[2].cmd == prefix + ["-c", f"program {{{elf}}} verify reset exit"]


def test_rp2350_detect_argv(popen):
    assert F.RP2350_SELECT == "if {[rp2350.rv0 was_examined]} {targets rp2350.rv0}"
    assert F.RP2350_HALT_GUARD == ("if {[[target current] curstate] ne {halted}} "
                                   '{echo "rig-not-halted [target current]"; shutdown error}')
    assert F.RP2350_ACTIVE_ECHO == 'echo "rig-active-core [target current]"'
    assert F.detect_cmds("E664", (RP2350,)) == [RP2350_PREFIX + [
        "-c", "init", "-c", F.RP2350_SELECT, "-c", "reset halt",
        "-c", F.RP2350_HALT_GUARD, "-c", F.RP2350_ACTIVE_ECHO, "-c", "shutdown"]]


def test_detect_chip_second_target(popen):
    popen.script = [(1, "Failed to connect multidrop", 0),
                    (0, "Info : [rp2040.core0] Cortex-M0+ r0p1 processor detected", 0)]
    assert F.detect_chip("E664") == "rp2040"
    assert "target/rp2350.cfg" in popen.procs[0].cmd and "target/rp2040.cfg" in popen.procs[1].cmd


def test_detect_halts_the_old_image(popen):
    """Spec §4.3: detection leaves the old image halted until program, so it
    cannot print a fresh-looking banner after t_flash. Every recipe halts."""
    for cmd in F.detect_cmds("E664", tuple(TARGETS.values())):
        assert any("reset halt" in c for c in cmd), cmd


def test_rp2350_detect_logs_the_architecture(popen, caplog):
    caplog.set_level(logging.INFO)
    popen.script = [(0, "rig-active-core rp2350.rv0\n", 0)]
    assert F.detect_chip("E664") == "rp2350"
    assert "chip detected: rp2350 (RISC-V, old image halted)" in caplog.text
    caplog.clear()
    popen.script = [(0, "Info : [rp2350.cm0] Cortex-M33 r1p0 processor detected\n"
                        "rig-active-core rp2350.cm0\n", 0)]
    assert F.detect_chip("E664") == "rp2350"
    assert "chip detected: rp2350 (Arm, old image halted)" in caplog.text


def test_not_halted_raises_without_trying_rp2040(popen):
    popen.script = [(1, "rig-not-halted rp2350.rv0\n", 0)]
    with pytest.raises(FlashError, match="rp2350 answered but rp2350.rv0 did not halt"):
        F.detect_chip("E664")
    assert len(popen.procs) == 1


def test_marker_counts_only_at_line_start(popen):
    """openocd quotes the failing Tcl source in its error text; the marker
    inside that quote is not the guard's echo."""
    popen.script = [(1, 'Error: in procedure ... {echo "rig-not-halted [target current]"; '
                        'shutdown error}', 0),
                    (0, "Info : [rp2040.core0] Cortex-M0+ r0p1 processor detected", 0)]
    assert F.detect_chip("E664") == "rp2040"


def test_detect_chip_none(popen):
    popen.script = [(1, "no device found", 0), (1, "unable to open CMSIS-DAP device E664", 0)]
    with pytest.raises(FlashError, match="powered") as exc:
        F.detect_chip("E664")
    # openocd's text tells "DUT unpowered" apart from "wrong probe serial".
    assert "unable to open CMSIS-DAP device E664" in str(exc.value)


def test_no_chip_error_keeps_every_candidates_output(popen):
    """An rp2350 reset failure that openocd reports itself must not hide
    behind rp2040's 'Failed to connect multidrop' (spec §5.2)."""
    popen.script = [(1, "Error: TARGET: rp2350.cm0 - Not halted", 0),
                    (1, "Failed to connect multidrop", 0)]
    with pytest.raises(FlashError, match="no known chip behind probe E664") as exc:
        F.detect_chip("E664")
    assert "rp2350:\nError: TARGET: rp2350.cm0 - Not halted" in str(exc.value)
    assert "rp2040:\nFailed to connect multidrop" in str(exc.value)


def test_core_name_identifies_the_family(popen):
    """stm32f4x.cfg connects to an F7 too; only the core name tells them apart."""
    popen.script = [(0, "Info : [stm32f4x.cpu] Cortex-M7 r1p0 processor detected", 0)]
    assert F.detect_chip("066DFF", (STM32F4,)) == "stm32f7x"


def test_unknown_core_raises(popen):
    popen.script = [(0, "Info : [stm32f4x.cpu] Cortex-M3 r2p1 processor detected", 0)]
    with pytest.raises(FlashError, match="Cortex-M3"):
        F.detect_chip("066DFF", (STM32F4,))


def test_stm32_without_core_line_raises(popen):
    popen.script = [(0, "ok", 0)]
    with pytest.raises(FlashError):
        F.detect_chip("066DFF", (STM32F4,))


def test_program_retries_then_fails(popen, elf):
    popen.script = [(1, "x", 0), (1, "y", 0), (1, "z", 0)]
    with pytest.raises(FlashError, match="z") as exc:
        F.program(elf, "E664", RP2040, retries=2)
    assert not isinstance(exc.value, F.FlashTimeout)
    assert len(popen.procs) == 3
    assert f"program {{{elf}}} verify reset exit" in popen.procs[0].cmd


def test_program_success_first_try(popen, elf):
    popen.script = [(0, "ok", 0)]
    F.program(elf, "E664", RP2040)
    assert len(popen.procs) == 1


def test_program_without_verify_and_reset(popen, elf):
    """Hand tool only (flash.py --no-verify/--no-reset): flash and stay halted
    so a debugger can attach. rig-run never passes these."""
    popen.script = [(0, "ok", 0)]
    F.program(elf, "E664", RP2040, verify=False, reset=False)
    assert popen.procs[0].cmd[-1] == f"program {{{elf}}} exit"


def test_rp2350_program_sequence(popen, elf):
    popen.script = [(0, "ok", 0)]
    F.program(elf, "E664", RP2350)
    assert popen.procs[0].cmd == RP2350_PREFIX + [
        "-c", "init", "-c", F.RP2350_SELECT, "-c", f"program {{{elf}}} verify",
        "-c", "poll off", "-c", "catch {reset run}", "-c", "shutdown"]


def test_rp2350_program_without_verify_and_reset_stays_halted(popen, elf):
    popen.script = [(0, "ok", 0)]
    F.program(elf, "E664", RP2350, verify=False, reset=False)
    assert popen.procs[0].cmd == RP2350_PREFIX + [
        "-c", "init", "-c", F.RP2350_SELECT, "-c", f"program {{{elf}}}", "-c", "shutdown"]


def test_unknown_target_name_gets_todays_argv(popen, elf):
    popen.script = [(0, "ok", 0)]
    F.program(elf, "E664", resolve_target("nrf52"))
    assert popen.procs[0].cmd == [
        "openocd", "-f", "interface/cmsis-dap.cfg", "-c", "adapter serial E664",
        "-f", "target/nrf52.cfg", "-c", "adapter speed 5000",
        "-c", f"program {{{elf}}} verify reset exit"]


def test_stm32_argv(popen, elf):
    fl = F.OpenocdFlasher.from_entry(entry("stm32f4x", probe_serial="066DFF",
                                           openocd_interface="interface/stlink.cfg"))
    prefix = ["openocd", "-f", "interface/stlink.cfg", "-c", "adapter serial 066DFF",
              "-f", "target/stm32f4x.cfg", "-c", F4_OVERRIDE]
    assert fl.detect_cmds() == [prefix + ["-c", "init; reset halt; shutdown"]]
    program = fl.program_cmd(elf)
    assert program == prefix + ["-c", f"program {{{elf}}} verify reset exit"]
    assert not any(c.startswith("adapter speed") for c in program)


def test_flasher_runs_what_the_dry_run_prints(popen, elf):
    """The selftest dry-run prints detect_cmds()/program_cmd(); detect and
    program must run exactly those, with the rig's interface and candidates."""
    fl = F.OpenocdFlasher.from_entry(entry("stm32f4x", probe_serial="066DFF",
                                           openocd_interface="interface/stlink.cfg"))
    popen.script = [(0, "Info : [stm32f4x.cpu] Cortex-M4 r0p1 processor detected", 0),
                    (0, "ok", 0)]
    assert fl.detect() == "stm32f4x"
    fl.program(elf)
    assert [p.cmd for p in popen.procs] == [*fl.detect_cmds(), fl.program_cmd(elf)]


def test_from_entry_override_only_for_own_dut(popen):
    """openocd_target replaces the rig's own cfg; the rp2350 attempt of an
    RP2040 rig keeps the stock rp2350 cfg."""
    fl = F.OpenocdFlasher.from_entry(entry("rp2040", openocd_target="target/my-rp2040.cfg"))
    first, second = fl.detect_cmds()
    assert "target/rp2350.cfg" in first
    assert "target/my-rp2040.cfg" in second and "target/rp2040.cfg" not in second
    assert fl.target.cfg == "target/my-rp2040.cfg"


def test_config_check_cmds(popen):
    """Config only: openocd parses the cfgs and exits without touching the probe's target."""
    cmds = F.OpenocdFlasher.from_entry(entry("rp2040")).config_check_cmds()
    assert len(cmds) == 2
    for cmd in cmds:
        assert cmd[-2:] == ["-c", "shutdown"]
        assert not any("init" in c for c in cmd), cmd


def test_budget_kills_a_hanging_openocd(popen, elf):
    popen.script = [(0, "", None)]
    t = time.monotonic()
    with pytest.raises(F.FlashTimeout) as exc:
        F.program(elf, "E664", RP2350, budget_s=0.2)
    assert time.monotonic() - t < 1.0
    assert popen.procs[0].killed
    assert (exc.value.step, exc.value.attempt, exc.value.attempts) == ("flash", 1, 3)
    assert "attempt 1/3" in str(exc.value)


def test_exhausted_budget_starts_no_openocd(popen):
    with pytest.raises(F.FlashTimeout, match="detect"):
        F.detect_chip("E664", budget_s=0)
    assert popen.procs == []


def test_retries_share_one_budget(popen, elf):
    popen.script = [(1, "x", 0.15), (1, "y", None)]
    with pytest.raises(F.FlashTimeout) as exc:
        F.program(elf, "E664", RP2350, budget_s=0.3)
    assert exc.value.attempt == 2 and popen.procs[1].killed
    assert len(popen.procs) == 2


def test_pump_runs_while_openocd_works(popen, elf):
    popen.script = [(0, "ok", 0.3)]
    stamps = []
    F.program(elf, "E664", RP2350, pump=lambda: stamps.append(time.monotonic()))
    assert len(stamps) >= 5
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert max(gaps) < 0.1           # far below rig-run's MAX_POLL_GAP_S = 0.5


def test_pump_exception_kills_openocd(popen):
    popen.script = [(0, "", None)]

    def cancel():
        raise RuntimeError("canceled")

    with pytest.raises(RuntimeError, match="canceled"):
        F.detect_chip("E664", pump=cancel)
    assert popen.procs[0].killed


def test_retry_pause_keeps_pumping(popen, elf, monkeypatch):
    monkeypatch.setattr(F, "RETRY_PAUSE_S", 0.1)
    popen.script = [(1, "x", 0), (0, "ok", 0)]
    calls = []
    F.program(elf, "E664", RP2350, pump=lambda: calls.append(1))
    assert len(calls) >= 3           # the pause between attempts went through pump


def test_flasher_passes_budget_and_pump(monkeypatch, elf):
    seen = {}

    def fake_detect(*a, **kw):
        seen["detect"] = (kw["budget_s"], kw["pump"])
        return "rp2350"

    def fake_program(*a, **kw):
        seen["flash"] = (kw["budget_s"], kw["pump"])

    monkeypatch.setattr(F, "detect_chip", fake_detect)
    monkeypatch.setattr(F, "program", fake_program)
    fl = F.OpenocdFlasher("E664", RP2350, F.RP_CANDIDATES)
    p = lambda: None  # noqa: E731
    assert fl.detect(budget_s=12.5, pump=p) == "rp2350"
    fl.program(elf, budget_s=7.0, pump=p)
    assert seen == {"detect": (12.5, p), "flash": (7.0, p)}
