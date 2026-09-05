"""Ppk2Rig without hardware: only the safety rules, driven by a fake device.

Rule 1 of this rig is "the output starts off and ends off"; the paths that could
silently break it (a failed calibration read during open, a failed OFF during
close) are the ones tested here.
"""
import logging

import pytest

from rig import ppk2


class FakeSer:
    def __init__(self):
        self.in_waiting = 0
        self.closed = False

    def read(self, n):                      # pragma: no cover - in_waiting is always 0
        return b""

    def reset_input_buffer(self):
        pass

    def close(self):
        self.closed = True


class FakeDev:
    """Records every call so the ORDER of open()'s steps can be asserted."""

    modifiers = True
    off_raises = False

    def __init__(self, *args, **kwargs):
        self.ser = FakeSer()
        self.calls = []

    def get_modifiers(self):
        self.calls.append("modifiers")
        return self.modifiers

    def use_source_meter(self):
        self.calls.append("source_meter")

    def set_source_voltage(self, mv):
        self.calls.append(("vdd", mv))

    def toggle_DUT_power(self, state):
        self.calls.append(("power", state))
        if state == "OFF" and self.off_raises:
            raise OSError("write failed: device gone")

    def start_measuring(self):
        self.calls.append("start")

    def stop_measuring(self):
        self.calls.append("stop")


@pytest.fixture
def fake(monkeypatch):
    made = []

    def factory(*args, **kwargs):
        dev = FakeDev(*args, **kwargs)
        made.append(dev)
        return dev

    monkeypatch.setattr(ppk2, "_PPK2", factory)
    return made


def test_open_switches_the_output_off_before_reading_calibration(fake):
    rig = ppk2.Ppk2Rig("/dev/fake").open()
    dev = fake[0]
    assert dev.calls.index(("power", "OFF")) < dev.calls.index("modifiers")
    assert rig.output_on is False
    rig.close()


def test_open_failure_powers_down_and_closes_the_port(fake):
    """A failed calibration read must not leave an already-powered DUT on: force_off
    is open().close(), and a failed __enter__ never reaches __exit__."""
    FakeDev.modifiers = None
    try:
        rig = ppk2.Ppk2Rig("/dev/fake")
        with pytest.raises(RuntimeError, match="Kalibrierdaten"):
            rig.open()
    finally:
        FakeDev.modifiers = True
    dev = fake[0]
    assert ("power", "OFF") in dev.calls
    assert dev.ser.closed is True
    assert rig.dev is None


def test_close_reports_a_failed_output_off(fake, caplog):
    rig = ppk2.Ppk2Rig("/dev/fake").open()
    rig.power_on()
    assert rig.output_on is True
    fake[0].off_raises = True
    with caplog.at_level(logging.WARNING, logger="rig.ppk2"):
        rig.close()                          # teardown continues ...
    assert "OFF failed" in caplog.text       # ... but says so
    assert rig.output_on is True             # the DUT may still be powered
    assert rig.dev is None
