import pytest

from rig.uart import (FirmwareSpec, SerialUart, SpecError, clean, parse_banner,
                      parse_tolerant, parse_wins)

BOOT = "boot,rig_selftest,chip=rp2350,work=float32,sys_clk_khz=150000,dwt_cyccnt=yes"
SPEC = ("spec,steps_per_window=10,forward_us=2000,backward_us=2500,optim_us=500,"
        "idle_ms=50,markers=D0:window|D1:forward|D2:backward|D3:optim")


def test_clean_strips_control_chars():
    assert clean("\x00boot,x") == "boot,x"


def test_parse_tolerant():
    parsed, rest = parse_tolerant(["win,1,10,50038,7505710", "garbage", "", "\x00boot,a"])
    assert [p["key"] for p in parsed] == ["win", "boot"]
    assert rest == ["garbage"]


def test_parse_banner_ok():
    spec = parse_banner(["stale,1", BOOT, SPEC, "win,0,10,50038,7505710"])
    assert spec.chip == "rp2350" and spec.sys_clk_khz == 150000 and spec.dwt_cyccnt
    assert spec.steps_per_window == 10
    assert spec.markers == {"window": 0, "forward": 1, "backward": 2, "optim": 3}
    assert spec.phase_us == {"forward": 2000, "backward": 2500, "optim": 500}
    assert spec.idle_ms == 50 and spec.window_ms() == 100.0


def test_parse_banner_uses_last_boot():
    old = BOOT.replace("rp2350", "rp2040")
    spec = parse_banner([old, SPEC, BOOT, SPEC])
    assert spec.chip == "rp2350"


def test_parse_banner_missing_spec():
    with pytest.raises(SpecError, match="spec"):
        parse_banner([BOOT, "win,0,10,1,1"])


def test_parse_banner_missing_boot():
    with pytest.raises(SpecError, match="boot"):
        parse_banner([SPEC])


def test_parse_banner_requires_window_marker():
    with pytest.raises(SpecError, match="window"):
        parse_banner([BOOT, SPEC.replace("D0:window", "D0:frame")])


def test_parse_wins():
    wins = parse_wins(["boot,x,chip=rp2350,sys_clk_khz=1,dwt_cyccnt=no",
                       "win,13,10,50038,7505710", "win,bad", "win,14,10,50039,7505711"])
    assert [(w.nr, w.steps, w.us, w.cyc) for w in wins] == [
        (13, 10, 50038, 7505710), (14, 10, 50039, 7505711)]


def test_firmware_spec_window_ms():
    s = FirmwareSpec("n", "rp2040", 125000, False, 4, {"window": 0}, {"a": 1000}, 10)
    assert s.window_ms() == 14.0


def test_serial_uart_start_twice_raises():
    """Test that calling start() twice without stop() raises RuntimeError."""
    u = SerialUart("dummy")
    # Fake serial object with read() that returns empty bytes
    class FakeSerial:
        def read(self, _):
            return b""
    u.ser = FakeSerial()
    u.start()
    try:
        with pytest.raises(RuntimeError, match="start\\(\\) called while a reader is running"):
            u.start()
    finally:
        u.stop()


def test_serial_uart_reader_error_propagates():
    """Test that exceptions in the reader thread are captured and re-raised in stop()."""
    u = SerialUart("dummy")
    # Fake serial object whose read() raises an exception
    class FakeSerial:
        def read(self, _):
            raise OSError("unplugged")
    u.ser = FakeSerial()
    u.start()
    with pytest.raises(RuntimeError, match="UART reader failed.*unplugged"):
        u.stop()
    # Verify thread is not alive after error
    assert u._thread is None or not u._thread.is_alive()
