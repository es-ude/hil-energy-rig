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
    (b"\x8f\xfe!rig,end", "��!rig,end [ohne Zeilenende]"),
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
    assert line == "x" * MAX_LINE_BYTES + " [ohne Zeilenende, gekuerzt]"
