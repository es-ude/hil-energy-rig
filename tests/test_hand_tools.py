"""Hand tools at the repo root (spec §9): each one imports and answers --help
without hardware, and drift.py's generic per-signal row is right."""
import argparse
import importlib.util
import logging
import math
import pathlib
import re
import shutil
import subprocess

import numpy as np
import pytest

from rig.flash import RP_CANDIDATES
from rig.targets import resolve_target
from tests._elf import write_elf

ROOT = pathlib.Path(__file__).parents[1]
TOOLS = ["drift.py", "smoke_ppk2.py", "uart_collect.py", "flash.py"]
TRAINING = re.compile(r"train|forward|backward|optim|e_step", re.IGNORECASE)


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not on PATH")
@pytest.mark.parametrize("tool", TOOLS)
def test_help_runs_without_hardware(tool):
    logs = ROOT / "logs"
    before = set(logs.iterdir()) if logs.is_dir() else set()
    r = subprocess.run(["uv", "run", "--frozen", "python", str(ROOT / tool), "--help"],
                       cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("usage:"), r.stdout
    assert TRAINING.search(r.stdout) is None, r.stdout
    after = set(logs.iterdir()) if logs.is_dir() else set()
    assert after == before, "--help must not open a log file"


def _drift():
    spec = importlib.util.spec_from_file_location("drift_tool", ROOT / "drift.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_drift_parse_signals():
    d = _drift()
    assert d.parse_signals("0, 3,7") == [0, 3, 7]
    assert d.parse_signals("7,0,7") == [0, 7]
    assert d.parse_signals("all") == list(range(8))
    assert d.parse_signals("none") == [] and d.parse_signals("") == []
    for bad in ("8", "x", "1,,2", "-1"):
        with pytest.raises(argparse.ArgumentTypeError):
            d.parse_signals(bad)


def test_drift_columns_have_no_spaces():
    cols = _drift().columns([0, 7])
    assert cols == ["t_s", "samples", "i_mean_uA", "e_window_mJ",
                    "signal_0_pulses", "signal_0_e_high_uJ",
                    "signal_7_pulses", "signal_7_e_high_uJ"]
    assert not any(" " in c for c in cols)


def test_drift_window_row_counts_complete_pulses_only():
    cur = np.full(1000, 1000.0, dtype=np.float32)
    bits = np.zeros(1000, dtype=np.uint8)
    for a, b in ((100, 200), (400, 500)):          # signal 0: two complete pulses
        bits[a:b] |= 0x01
    bits[300:350] |= 0x80                          # signal 7: one complete pulse ...
    bits[900:] |= 0x80                             # ... and one clipped at the end
    cur[bits != 0] = 2000.0
    row = _drift().window_row(12.34, cur, bits, [0, 3, 7])
    assert row["t_s"] == 12.3 and row["samples"] == 1000
    # 350 samples at 2000 uA, 650 at 1000 uA
    assert row["i_mean_uA"] == pytest.approx(1350.0)
    assert row["e_window_mJ"] == pytest.approx(3.3 * 1_350_000 * 1e-5 / 1e3)
    assert row["signal_0_pulses"] == 2
    assert row["signal_0_e_high_uJ"] == pytest.approx(3.3 * 100 * 2000 * 1e-5)   # 6.6 uJ
    assert row["signal_7_pulses"] == 1
    assert row["signal_7_e_high_uJ"] == pytest.approx(3.3 * 50 * 2000 * 1e-5)    # 3.3 uJ
    assert row["signal_3_pulses"] == 0 and math.isnan(row["signal_3_e_high_uJ"])


def test_drift_window_row_empty_window():
    row = _drift().window_row(0.0, np.zeros(0, np.float32), np.zeros(0, np.uint8), [1])
    assert row["samples"] == 0
    assert math.isnan(row["i_mean_uA"]) and math.isnan(row["e_window_mJ"])
    assert row["signal_1_pulses"] == 0 and math.isnan(row["signal_1_e_high_uJ"])


def _uart_collect():
    spec = importlib.util.spec_from_file_location("uart_collect_tool", ROOT / "uart_collect.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeSerial:
    """serial.Serial stand-in: the scripted chunks, then nothing."""

    def __init__(self, chunks):
        self.chunks = list(chunks)

    def __call__(self, *args, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n):
        return self.chunks.pop(0) if self.chunks else b""


@pytest.mark.parametrize("tail,expected", [
    (b"\x8f\xfe!rig,end", "��!rig,end [no line ending]"),
    (b"", None),
    (b"\r\n  \r", None),
])
def test_uart_collect_keeps_the_unterminated_tail(monkeypatch, tail, expected):
    """At a baud mismatch the garbage never ends with a newline: the tail is
    the best clue and must be shown, marked, never as a control event."""
    from rig.uart import control_event
    uc = _uart_collect()
    monkeypatch.setattr(uc, "drain", lambda ser: 0)
    monkeypatch.setattr(uc.serial, "Serial", _FakeSerial([b"\r\nboot,fw\r\nhel", b"lo\r\n", tail]))
    lines = uc.read_lines("/dev/null", 115200, 0.05, logging.getLogger("t"))
    assert lines[:2] == ["boot,fw", "hello"]
    assert lines[2:] == ([expected] if expected else [])
    assert all(control_event(line) is None for line in lines)


def test_uart_collect_caps_the_unterminated_tail(monkeypatch):
    from rig.uart import MAX_LINE_BYTES
    uc = _uart_collect()
    monkeypatch.setattr(uc, "drain", lambda ser: 0)
    monkeypatch.setattr(uc.serial, "Serial", _FakeSerial([b"x" * (3 * MAX_LINE_BYTES)]))
    (line,) = uc.read_lines("/dev/null", 115200, 0.05, logging.getLogger("t"))
    assert line == "x" * MAX_LINE_BYTES + " [no line ending, truncated]"


def _flash_tool(monkeypatch, tmp_path, argv, result=None):
    """flash.main()'s environment without hardware; returns (tool, program calls)."""
    calls = []
    def program(*args, **kwargs):
        calls.append((args, kwargs))
        return result

    monkeypatch.setattr("rig.flash.program", program)
    spec = importlib.util.spec_from_file_location("flash_tool", ROOT / "flash.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)          # after the patch: it imports program by name

    def no_uart(serial):
        raise mod.devices.DeviceNotFound("no CDC port")

    monkeypatch.setattr(mod.devices, "warn_if_pico_usb_connected", lambda: None)
    monkeypatch.setattr(mod.devices, "find_probe_uart", no_uart)
    monkeypatch.setattr("rig.logging_setup.LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr("sys.argv", ["flash.py", *argv])
    return mod, calls


def test_flash_tool_refuses_wrong_arch(tmp_path, monkeypatch, caplog):
    elf = write_elf(tmp_path / "fw.elf", "riscv")
    tool, calls = _flash_tool(monkeypatch, tmp_path,
                              [str(elf), "--target", "rp2040", "--probe-serial", "E664"])
    assert tool.main() == 2
    assert calls == []
    assert ("flash", logging.ERROR, "elf is riscv, rp2040 runs arm only") in caplog.record_tuples


def test_flash_tool_unknown_target_skips_arch_check(tmp_path, monkeypatch, caplog):
    elf = write_elf(tmp_path / "fw.elf", "riscv")
    tool, calls = _flash_tool(monkeypatch, tmp_path,
                              [str(elf), "--target", "nrf52", "--probe-serial", "E664",
                               "--interface", "interface/stlink.cfg"])
    assert tool.main() == 0
    ((args, kwargs),) = calls
    assert args[:4] == (elf.resolve(), "E664", resolve_target("nrf52"), 2)
    assert kwargs == {"interface": "interface/stlink.cfg", "khz": None,
                      "verify": True, "reset": True}
    assert "unknown target nrf52: plain recipe, ELF architecture not checked" in caplog.messages


def test_flash_tool_auto_checks_the_detected_chip(tmp_path, monkeypatch, caplog):
    """The default --target auto detects over the RP chips with the given probe
    settings, then checks the ELF against the chip it found."""
    seen = []

    def detect(*args, **kwargs):
        seen.append((args, kwargs))
        return "rp2040"

    monkeypatch.setattr("rig.flash.detect_chip", detect)    # flash.py imports it by name
    elf = write_elf(tmp_path / "fw.elf", "riscv")
    tool, calls = _flash_tool(monkeypatch, tmp_path,
                              [str(elf), "--probe-serial", "E664",
                               "--interface", "interface/stlink.cfg", "--khz", "1000"])
    assert tool.main() == 2
    assert calls == []
    assert ("flash", logging.ERROR, "elf is riscv, rp2040 runs arm only") in caplog.record_tuples
    ((args, kwargs),) = seen
    serial, candidates, _log, interface, khz = args
    assert (serial, candidates, interface, khz, kwargs) == (
        "E664", RP_CANDIDATES, "interface/stlink.cfg", 1000, {})


@pytest.mark.parametrize("error,reason", [("boom", "boom"), ("", "openocd gave no reason")])
def test_flash_tool_warns_when_the_final_reset_was_not_confirmed(tmp_path, monkeypatch, caplog,
                                                                 error, reason):
    """Without a banner check, this warning is all that says the chip may still be halted."""
    elf = write_elf(tmp_path / "fw.elf")
    tool, _ = _flash_tool(monkeypatch, tmp_path,
                          [str(elf), "--target", "rp2350", "--probe-serial", "E664"],
                          result=error)
    assert tool.main() == 0
    assert ("flash", logging.WARNING,
            f"final reset not confirmed: {reason}. Flashing succeeded; if the UART "
            "shows no banner, power-cycle the DUT.") in caplog.record_tuples


def test_flash_tool_refuses_an_unreadable_elf(tmp_path, monkeypatch, caplog):
    elf = write_elf(tmp_path / "fw.elf")
    elf.chmod(0o000)
    tool, calls = _flash_tool(monkeypatch, tmp_path,
                              [str(elf), "--target", "rp2040", "--probe-serial", "E664"])
    assert tool.main() == 2
    assert calls == []
    assert any(r.levelno == logging.ERROR for r in caplog.records)
