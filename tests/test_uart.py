import time

import pytest

from rig.uart import SerialUart, SpecError, clean, parse_banner, parse_tolerant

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
    assert spec.channels == {0: "window", 1: "forward", 2: "backward", 3: "optim"}
    assert spec.fields["steps_per_window"] == "10" and spec.fields["idle_ms"] == "50"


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


def test_serial_uart_exit_closes_on_reader_error():
    """Test that __exit__ closes the serial port even when stop() raises."""
    u = SerialUart("dummy")
    # Fake serial object whose read() raises and tracks close() call
    class FakeSerial:
        def __init__(self):
            self.closed = False
        def read(self, _):
            raise OSError("unplugged")
        def close(self):
            self.closed = True

    fake = FakeSerial()
    u.ser = fake
    u.start()
    time.sleep(0.05)  # Let error occur in background thread

    # __exit__ should raise RuntimeError but still close the port
    with pytest.raises(RuntimeError, match="UART reader failed.*unplugged"):
        u.__exit__(None, None, None)

    # Verify port was closed despite the error
    assert fake.closed is True
    assert u.ser is None


def test_serial_uart_opens_port_exclusively(monkeypatch):
    """2026-09-06 on the hardware: a second reader on the probe UART made the
    running job die with 'device reports readiness to read but returned no
    data (multiple access on port?)'. TIOCEXCL keeps hand tools out."""
    calls = []

    class FakeSerial:
        def __init__(self, port, baud, **kw):
            calls.append((port, baud, kw))

        def close(self):
            pass

    monkeypatch.setattr("rig.uart.serial.Serial", FakeSerial)
    with SerialUart("/dev/x", 115200):
        pass
    assert calls and calls[0][2].get("exclusive") is True


B = "boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes"


def test_chan_line_gives_channels_and_fields():
    s = parse_banner([B, "spec,steps_per_window=10,config=c,chan=D0:window|D6:dataload,foo=1"])
    assert s.channels == {0: "window", 6: "dataload"}
    assert s.fields == {"steps_per_window": "10", "foo": "1"}
    assert s.config == "c" and s.channel_of("dataload") == 6 and s.channel_of("x") is None


def test_markers_is_an_alias_and_chan_wins():
    assert parse_banner([B, "spec,markers=D0:window|D1:forward"]).channels == {0: "window", 1: "forward"}
    assert parse_banner([B, "spec,markers=D0:window,chan=D2:x"]).channels == {2: "x"}


def test_no_window_needed_and_no_channels_ok():
    assert parse_banner([B, "spec,chan=D3:only"]).channels == {3: "only"}
    assert parse_banner([B, "spec,config=c"]).channels == {}


@pytest.mark.parametrize("chan", ["D8:x", "D0:a|D0:b", "D0:a|D1:a", "D0:=cmd", "D0:1abc",
                                  "D0:" + "a" * 17, "X0:a", "D0", "D0:", "D:a"])
def test_bad_channels_are_spec_errors(chan):
    with pytest.raises(SpecError):
        parse_banner([B, f"spec,chan={chan}"])
