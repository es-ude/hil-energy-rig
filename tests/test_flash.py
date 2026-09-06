import subprocess
import types

import pytest

from rig import flash as F
from rig.backends import FlashError


def test_openocd_cmd_pins_adapter_serial(monkeypatch):
    monkeypatch.setattr(F, "openocd_bin", lambda: "/usr/bin/openocd")
    cmd = F.openocd_cmd("E664", "rp2350", 5000, ["init; shutdown"])
    assert cmd[:5] == ["/usr/bin/openocd", "-f", "interface/cmsis-dap.cfg",
                       "-c", "adapter serial E664"]
    assert "target/rp2350.cfg" in cmd and "adapter speed 5000" in cmd
    assert cmd[-1] == "init; shutdown"


def _fake_run(results):
    calls = []

    def run(cmd, capture_output, text):
        calls.append(cmd)
        rc, out = results.pop(0)
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="")
    return run, calls


def test_detect_chip_second_target(monkeypatch):
    monkeypatch.setattr(F, "openocd_bin", lambda: "openocd")
    run, calls = _fake_run([(1, "Failed to connect multidrop"),
                            (0, "Info : [rp2040.core0] Cortex-M0+ r0p1 processor detected")])
    monkeypatch.setattr(F.subprocess, "run", run)
    assert F.detect_chip("E664") == "rp2040"
    assert "target/rp2350.cfg" in calls[0] and "target/rp2040.cfg" in calls[1]


def test_detect_chip_none(monkeypatch):
    monkeypatch.setattr(F, "openocd_bin", lambda: "openocd")
    run, _ = _fake_run([(1, "no device found"),
                        (1, "unable to open CMSIS-DAP device E664")])
    monkeypatch.setattr(F.subprocess, "run", run)
    with pytest.raises(FlashError, match="powered") as exc:
        F.detect_chip("E664")
    # Der openocd-Text unterscheidet "DUT stromlos" von "falsche Probe-Serial".
    assert "unable to open CMSIS-DAP device E664" in str(exc.value)


def test_program_retries_then_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(F, "openocd_bin", lambda: "openocd")
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    run, calls = _fake_run([(1, "x"), (1, "y"), (1, "z")])
    monkeypatch.setattr(F.subprocess, "run", run)
    elf = tmp_path / "a.elf"; elf.write_bytes(b"x")
    with pytest.raises(FlashError, match="z"):
        F.program(elf, "E664", "rp2350", retries=2)
    assert len(calls) == 3
    assert f"program {{{elf}}} verify reset exit" in calls[0]


def test_program_success_first_try(monkeypatch, tmp_path):
    monkeypatch.setattr(F, "openocd_bin", lambda: "openocd")
    run, calls = _fake_run([(0, "ok")])
    monkeypatch.setattr(F.subprocess, "run", run)
    elf = tmp_path / "a.elf"; elf.write_bytes(b"x")
    F.program(elf, "E664", "rp2350")
    assert len(calls) == 1


def test_program_without_verify_and_reset(monkeypatch, tmp_path):
    """Hand tool only (flash.py --no-verify/--no-reset): flash and stay halted
    so a debugger can attach. rig-run never passes these."""
    monkeypatch.setattr(F, "openocd_bin", lambda: "openocd")
    run, calls = _fake_run([(0, "ok")])
    monkeypatch.setattr(F.subprocess, "run", run)
    elf = tmp_path / "a.elf"; elf.write_bytes(b"x")
    F.program(elf, "E664", "rp2350", verify=False, reset=False)
    assert calls[0][-1] == f"program {{{elf}}} exit"
