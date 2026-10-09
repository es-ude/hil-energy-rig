import logging
import subprocess
import time

import pytest

from rig import flash as F
from rig.backends import FlashError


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
    cmd = F.openocd_cmd("E664", "rp2350", 5000, ["init; shutdown"])
    assert cmd[:5] == ["/usr/bin/openocd", "-f", "interface/cmsis-dap.cfg",
                       "-c", "adapter serial E664"]
    assert "target/rp2350.cfg" in cmd and "adapter speed 5000" in cmd
    assert cmd[-1] == "init; shutdown"


def test_detect_chip_second_target(popen):
    popen.script = [(1, "Failed to connect multidrop", 0),
                    (0, "Info : [rp2040.core0] Cortex-M0+ r0p1 processor detected", 0)]
    assert F.detect_chip("E664") == "rp2040"
    assert "target/rp2350.cfg" in popen.procs[0].cmd and "target/rp2040.cfg" in popen.procs[1].cmd


def test_detect_halts_the_old_image(popen):
    """Spec §4.3: detection leaves the old image halted until program, so it
    cannot print a fresh-looking banner after t_flash."""
    popen.script = [(0, "Info : [rp2350.cm0] processor detected", 0)]
    assert F.detect_chip("E664") == "rp2350"
    assert "reset halt" in popen.procs[0].cmd[-1]
    assert popen.procs[0].cmd[-1] == "init; reset halt; shutdown"


def test_detect_chip_none(popen):
    popen.script = [(1, "no device found", 0), (1, "unable to open CMSIS-DAP device E664", 0)]
    with pytest.raises(FlashError, match="powered") as exc:
        F.detect_chip("E664")
    # openocd's text tells "DUT unpowered" apart from "wrong probe serial".
    assert "unable to open CMSIS-DAP device E664" in str(exc.value)


def test_program_retries_then_fails(popen, elf):
    popen.script = [(1, "x", 0), (1, "y", 0), (1, "z", 0)]
    with pytest.raises(FlashError, match="z") as exc:
        F.program(elf, "E664", "rp2350", retries=2)
    assert not isinstance(exc.value, F.FlashTimeout)
    assert len(popen.procs) == 3
    assert f"program {{{elf}}} verify reset exit" in popen.procs[0].cmd


def test_program_success_first_try(popen, elf):
    popen.script = [(0, "ok", 0)]
    F.program(elf, "E664", "rp2350")
    assert len(popen.procs) == 1


def test_program_without_verify_and_reset(popen, elf):
    """Hand tool only (flash.py --no-verify/--no-reset): flash and stay halted
    so a debugger can attach. rig-run never passes these."""
    popen.script = [(0, "ok", 0)]
    F.program(elf, "E664", "rp2350", verify=False, reset=False)
    assert popen.procs[0].cmd[-1] == f"program {{{elf}}} exit"


def test_hand_tool_positional_signatures_still_work(popen, elf):
    """Root flash.py calls detect_chip(serial, khz, log) and
    program(elf, serial, target, khz, retries, log, verify=, reset=)."""
    popen.script = [(0, "Info : [rp2350.cm0] processor detected", 0), (0, "ok", 0)]
    log = logging.getLogger("t")
    assert F.detect_chip("E664", 5000, log) == "rp2350"
    F.program(elf, "E664", "rp2350", 5000, 2, log, verify=True, reset=True)


def test_budget_kills_a_hanging_openocd(popen, elf):
    popen.script = [(0, "", None)]
    t = time.monotonic()
    with pytest.raises(F.FlashTimeout) as exc:
        F.program(elf, "E664", "rp2350", budget_s=0.2)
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
        F.program(elf, "E664", "rp2350", budget_s=0.3)
    assert exc.value.attempt == 2 and popen.procs[1].killed
    assert len(popen.procs) == 2


def test_pump_runs_while_openocd_works(popen, elf):
    popen.script = [(0, "ok", 0.3)]
    stamps = []
    F.program(elf, "E664", "rp2350", pump=lambda: stamps.append(time.monotonic()))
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
    F.program(elf, "E664", "rp2350", pump=lambda: calls.append(1))
    assert len(calls) >= 3           # the pause between attempts went through pump


def test_flasher_passes_budget_and_pump(monkeypatch, elf):
    seen = {}

    def fake_detect(serial, khz, log=None, **kw):
        seen["detect"] = kw
        return "rp2350"

    def fake_program(elf_, serial, target, khz, log=None, **kw):
        seen["flash"] = kw

    monkeypatch.setattr(F, "detect_chip", fake_detect)
    monkeypatch.setattr(F, "program", fake_program)
    fl = F.OpenocdFlasher("E664", "rp2350")
    p = lambda: None  # noqa: E731
    assert fl.detect(budget_s=12.5, pump=p) == "rp2350"
    fl.program(elf, budget_s=7.0, pump=p)
    assert seen == {"detect": {"budget_s": 12.5, "pump": p},
                    "flash": {"budget_s": 7.0, "pump": p}}
