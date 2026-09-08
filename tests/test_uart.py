import time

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


from rig.uart import (PHASE_CYC_KEYS, WinLine, expected_occurrences, phase_cycles)

SPEC2 = ("spec,steps_per_window=10,batch=8,config=har_float32,"
         "markers=D0:window|D1:forward|D2:backward|D3:optim")
WIN2 = ("win,7,10,412345,61851750,fwd_cyc=24000000,bwd_cyc=32000000,"
        "opt_cyc=1500000,epoch=2,step=27,loss=1.2345")


def test_parse_banner_config_and_batch():
    spec = parse_banner([BOOT, SPEC2])
    assert spec.config == "har_float32" and spec.batch == 8
    assert spec.phase_us == {} and spec.idle_ms == 0


def test_parse_banner_defaults_without_config_and_batch():
    spec = parse_banner([BOOT, SPEC])
    assert spec.config is None and spec.batch == 1


def test_parse_wins_keeps_positional_and_collects_extras():
    w = parse_wins([WIN2, "win,8,10,412300,61845000"])
    assert (w[0].nr, w[0].steps, w[0].us, w[0].cyc) == (7, 10, 412345, 61851750)
    assert w[0].extra["fwd_cyc"] == "24000000" and w[0].loss == 1.2345
    assert w[0].cycles("bwd_cyc") == 32000000 and w[0].cycles("opt_cyc") == 1500000
    assert w[1].extra == {} and w[1].loss is None and w[1].cycles("fwd_cyc") is None
    assert parse_wins(["win,9,10,1,1,loss=nan"])[0].loss is None


def test_win_acc_is_hits_over_n_in_unit_range_and_never_raises():
    """The contract (INTERFACE-419 §3) is acc=<hits>/<n>, nothing else: a bare
    number is what a truncated 'acc=6/8' looks like ('acc=6'), so it is None,
    not 6.0. Out of [0, 1], nan, n=0, garbage, absent: None. Never raises --
    one bad UART line must not abort a run (parse_tolerant's contract)."""
    def acc(field):
        return parse_wins([f"win,1,10,1,1,loss=1.0,{field}"])[0].acc
    assert acc("acc=6/8") == 0.75 and acc("acc=0/8") == 0.0 and acc("acc=8/8") == 1.0
    assert acc("acc=0.75") is None and acc("acc=6") is None
    assert acc("acc=9/8") is None and acc("acc=-1/8") is None and acc("acc=1/2/3") is None
    assert acc("acc=nan") is None and acc("acc=inf") is None and acc("acc=6/0") is None
    assert acc("acc=x/y") is None and acc("acc=") is None and acc("other=1") is None
    assert acc("acc=" + "1" * 400 + "/1") is None          # OverflowError, not a traceback


def test_expected_occurrences():
    assert expected_occurrences("forward", 10, 8) == 80
    assert expected_occurrences("backward", 10, 8) == 80
    assert expected_occurrences("optim", 10, 8) == 10
    assert expected_occurrences("window", 10, 8) == 1
    assert expected_occurrences("other", 10, 8) == 10
    assert expected_occurrences("forward", 10, 1) == 10


def test_phase_cycles_per_occurrence():
    wins = [WinLine(1, 10, 412345, 61851750, {"fwd_cyc": "24000000", "bwd_cyc": "32000000",
                                              "opt_cyc": "1500000"}),
            WinLine(2, 10, 412345, 61851752, {"fwd_cyc": "24000080", "bwd_cyc": "32000000",
                                              "opt_cyc": "1500010"})]
    markers = {"window": 0, "forward": 1, "backward": 2, "optim": 3}
    cyc = phase_cycles(wins, steps=10, batch=8, markers=markers)
    assert cyc["window"] == 61851751.0
    assert cyc["forward"] == (24000000 + 24000080) / 2 / 80
    assert cyc["backward"] == 32000000 / 80 and cyc["optim"] == 1500005 / 10


def test_phase_cycles_without_extras_gives_window_only():
    cyc = phase_cycles([WinLine(1, 10, 50038, 7505710, {})], 10, 1,
                       {"window": 0, "forward": 1})
    assert cyc == {"window": 7505710.0}
