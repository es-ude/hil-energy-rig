import collections
import threading
import time

import pytest

import rig.uart
from rig.uart import (CONTROL_END, CONTROL_START, CUT_MARKER, CUT_PREFIX, MAX_LINE_BYTES,
                      SerialUart, SpecError, UartLine, clean, control_event, parse_banner,
                      parse_tolerant)

B = "boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes"


# -- records ----------------------------------------------------------------

def test_clean_strips_control_chars():
    assert clean("\x00boot,x") == "boot,x"


def test_parse_tolerant():
    parsed, rest = parse_tolerant(["out,1,10,50038", "garbage", "", "\x00boot,a"])
    assert [p["key"] for p in parsed] == ["out", "boot"]
    assert rest == ["garbage"]


@pytest.mark.parametrize("line,event", [
    ("!rig,start", "start"),
    ("!rig,end", "end"),
    ("\x00!rig,start\r", "start"),          # power-on garbage byte, CR left by the reader
    ("  !rig,end  ", "end"),
    ("x!rig,start", None),
    ("!rig,start,1", None),
    ("!rig,started", None),
    ("!RIG,START", None),
    ("!rig,end!rig,start", None),
    ("printf: !rig,end", None),
    ("!rig", None),
    ("", None),
])
def test_control_event_is_exact_match_after_clean(line, event):
    assert control_event(line) == event


def test_control_words():
    assert (CONTROL_START, CONTROL_END) == ("!rig,start", "!rig,end")


def test_parse_banner_ok():
    spec = parse_banner(["stale,1", B, "spec,config=c1,signals=0|1|4,foo=1", "out,0"])
    assert spec.name == "fw" and spec.chip == "rp2350"
    assert spec.sys_clk_khz == 150000 and spec.dwt_cyccnt
    assert spec.signals == frozenset({0, 1, 4})
    assert spec.config == "c1"
    assert spec.fields == {"foo": "1"}


def test_parse_banner_signals_none_is_pure_power_capture():
    spec = parse_banner([B, "spec,config=c,signals=none"])
    assert spec.signals == frozenset()


def test_parse_banner_uses_last_boot():
    old = B.replace("rp2350", "rp2040")
    spec = parse_banner([old, "spec,config=c,signals=0", B, "spec,config=c,signals=7"])
    assert spec.chip == "rp2350" and spec.signals == frozenset({7})


def test_parse_banner_missing_spec():
    with pytest.raises(SpecError, match="spec"):
        parse_banner([B, "out,0,10,1,1"])


def test_parse_banner_missing_boot():
    with pytest.raises(SpecError, match="boot"):
        parse_banner(["spec,config=c,signals=0"])


@pytest.mark.parametrize("spec", ["spec,chan=D0:window|D6:dataload",
                                  "spec,markers=D0:window|D1:forward",
                                  "spec,config=c,chan=D3:only"])
def test_old_chan_or_markers_spec_is_refused(spec):
    with pytest.raises(SpecError, match="older rig_marker; rebuild"):
        parse_banner([B, spec])


def test_chan_next_to_signals_is_not_a_field():
    s = parse_banner([B, "spec,config=c,signals=3,chan=D3:x"])
    assert s.signals == frozenset({3}) and s.fields == {}


@pytest.mark.parametrize("spec", ["spec,config=c", "spec,signals=", "spec,config=c,signals="])
def test_missing_signals_is_a_spec_error(spec):
    with pytest.raises(SpecError, match="no signals="):
        parse_banner([B, spec])


@pytest.mark.parametrize("signals", ["8", "0|8", "0|0", "-1", "a", "D0", "0|", "|1",
                                     "NONE", "none|1", " 1"])
def test_bad_signals_are_spec_errors(signals):
    with pytest.raises(SpecError):
        parse_banner([B, f"spec,config=c,signals={signals}"])


def test_err_record_instead_of_spec():
    with pytest.raises(SpecError, match="invalid config.*pin_d0"):
        parse_banner([B, "err,signals,pin_d0"])


def test_control_lines_in_the_banner_are_ignored_by_the_parser():
    spec = parse_banner([B, "spec,config=c,signals=0", "!rig,start"])
    assert spec.signals == frozenset({0})


def test_parse_banner_malformed_boot():
    with pytest.raises(SpecError, match="malformed banner"):
        parse_banner(["boot,fw,chip=rp2350,sys_clk_khz=fast", "spec,config=c,signals=0"])


def test_missing_config_is_a_spec_error():
    """config= is mandatory: check_spec always compares it with the manifest."""
    for spec in ("spec,signals=0", "spec,config=,signals=0"):
        with pytest.raises(SpecError, match="no config="):
            parse_banner([B, spec])


@pytest.mark.parametrize("boot,spec,key", [
    (B, "spec,config=c,signals=0,signals=none", "signals"),       # extra_spec = "signals=none"
    (B, "spec,config=c,signals=0,config=other", "config"),
    (B, "spec,config=c,signals=0,k=1,k=2", "k"),
    (B + ",chip=rp2040", "spec,config=c,signals=0", "chip"),      # extra_boot = "chip=rp2040"
    (B + ",sys_clk_khz=125000", "spec,config=c,signals=0", "sys_clk_khz"),
])
def test_duplicate_keys_are_spec_errors(boot, spec, key):
    """extra_boot / extra_spec must not override what the library emits: the
    last value would win and hide the real one (signals=none would skip the
    wiring check of a driven signal)."""
    with pytest.raises(SpecError, match=f"duplicate key {key}="):
        parse_banner([boot, spec])


def test_banner_is_read_from_the_last_boot_record_not_a_lookalike():
    """Application output 'boot,stage2' after the banner is not a boot record."""
    spec = parse_banner([B, "spec,config=c,signals=0", "boot,stage2", "out,1"])
    assert spec.name == "fw" and spec.signals == frozenset({0}) and spec.config == "c"


# -- serial reader ----------------------------------------------------------

class FakeClock:
    """Stands in for the `time` module inside rig.uart: the fake port sets
    `now` to the scripted arrival time of the bytes it returns."""

    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now + 1000.0


class FakeSerial:
    """pyserial stand-in: a script of (arrival time, bytes). read(n) returns at
    most n bytes of the next chunk; idle reads block 1 ms like timeout=0.01."""

    def __init__(self, clock, port, baud, **kw):
        self.clock, self.port, self.baud, self.kw = clock, port, baud, kw
        self.script = collections.deque()
        self.lock = threading.Lock()
        self.reads = []
        self.fail = None
        self.closed = False

    def feed(self, t, data):
        with self.lock:
            self.script.append((t, data))

    @property
    def in_waiting(self):
        with self.lock:
            return len(self.script[0][1]) if self.script else 0

    def read(self, n):
        with self.lock:
            self.reads.append(n)
            if self.script:
                t, data = self.script.popleft()
                if len(data) > n:
                    self.script.appendleft((t, data[n:]))
                self.clock.now = t
                return data[:n]
            if self.fail is not None:
                raise self.fail
        time.sleep(0.001)
        return b""

    def reset_input_buffer(self):
        pass

    def close(self):
        self.closed = True


@pytest.fixture
def port(monkeypatch):
    clock = FakeClock()
    made = []

    def factory(port, baud, **kw):
        s = FakeSerial(clock, port, baud, **kw)
        made.append(s)
        return s

    monkeypatch.setattr("rig.uart.serial.Serial", factory)
    monkeypatch.setattr(rig.uart, "time", clock)       # only rig.uart's clock is faked
    return made


def collect(u, n, timeout=2.0):
    out, t_end = [], time.monotonic() + timeout
    while len(out) < n and time.monotonic() < t_end:
        out += u.poll()
        time.sleep(0.001)
    return out


def test_serial_uart_opens_port_exclusively_with_short_timeout(port):
    """2026-09-06 on the hardware: a second reader on the probe UART made the
    running job die with 'device reports readiness to read but returned no
    data (multiple access on port?)'. TIOCEXCL keeps hand tools out."""
    with SerialUart("/dev/x", 115200):
        pass
    assert port[0].port == "/dev/x" and port[0].baud == 115200
    assert port[0].kw.get("exclusive") is True
    assert port[0].kw.get("timeout") == 0.01
    assert port[0].closed


def test_lines_are_stamped_when_their_newline_arrives(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"a\n")
        port[0].feed(102.5, b"b\n")
        u.start()
        lines = collect(u, 2)
        u.stop()
    assert lines == [UartLine("a", 101.0, 1101.0), UartLine("b", 102.5, 1102.5)]


def test_chunk_with_several_lines_shares_its_read_stamp(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"\r\nboot,x\r\n\r\nspec,config=c,signals=0\r\n\x00\r\n\r\n!rig,start\r\n")
        u.start()
        lines = collect(u, 3)
        u.stop()
    # the records' leading \r\n and a lone garbage byte give no lines
    assert [(l.text, l.t_mono) for l in lines] == [
        ("boot,x", 101.0), ("spec,config=c,signals=0", 101.0), ("!rig,start", 101.0)]
    assert control_event(lines[2].text) == "start"


def test_reads_take_what_is_waiting_never_a_fixed_4096(port):
    chunk = b"line one\nline two\n"
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, chunk)
        u.start()
        collect(u, 2)
        u.stop()
    assert len(chunk) in port[0].reads
    assert set(port[0].reads) <= {1, len(chunk)}


def test_partial_line_is_stamped_by_the_read_that_completes_it(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"hel")
        port[0].feed(101.2, b"lo\nwor")
        port[0].feed(101.4, b"ld\n")
        u.start()
        lines = collect(u, 2)
        u.stop()
    assert [(l.text, l.t_mono) for l in lines] == [("hello", 101.2), ("world", 101.4)]


def test_stop_returns_unpolled_lines_and_the_unterminated_tail(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"done\n")
        port[0].feed(101.3, b"no newline")
        u.start()
        t_end = time.monotonic() + 2.0
        while port[0].script and time.monotonic() < t_end:
            time.sleep(0.001)
        lines = u.stop()
        assert u.stop() == []                    # second stop: nothing left, no thread
    assert [(l.text, l.t_mono) for l in lines] == [("done", 101.0), ("no newline", 101.3)]


def test_lookalike_lines_are_not_events(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"x!rig,start\n!rig,start,1\n!RIG,START\n!rig,started\n"
                            b"value=3 !rig,end\n\x00!rig,end\r\n")
        u.start()
        lines = collect(u, 6)
        u.stop()
    assert [control_event(l.text) for l in lines] == [None, None, None, None, None, "end"]


def test_reader_error_surfaces_on_poll_and_stop_keeps_the_lines(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"last words\n")
        port[0].fail = OSError("unplugged")
        u.start()
        u._thread.join(1.0)
        assert not u._thread.is_alive()
        with pytest.raises(RuntimeError, match="UART reader failed: unplugged"):
            u.poll()
        with pytest.raises(RuntimeError, match="UART reader failed"):
            u.poll()                             # stays failed
        assert [l.text for l in u.stop()] == ["last words"]


def test_exit_closes_the_port_after_a_reader_error_without_raising(port):
    u = SerialUart("/dev/x")
    with u:
        port[0].fail = OSError("unplugged")
        u.start()
        u._thread.join(1.0)
    assert port[0].closed and u.ser is None and u._thread is None


def test_start_twice_raises_and_restart_after_stop_works(port):
    with SerialUart("/dev/x") as u:
        u.start()
        with pytest.raises(RuntimeError, match="start\\(\\) called while a reader is running"):
            u.start()
        u.stop()
        port[0].feed(101.0, b"again\n")
        u.start()
        assert [l.text for l in collect(u, 1)] == ["again"]


def test_start_before_open_raises():
    with pytest.raises(RuntimeError, match="before the port was opened"):
        SerialUart("/dev/x").start()


def test_drain_only_before_start(port):
    with SerialUart("/dev/x") as u:
        u.start()
        with pytest.raises(RuntimeError, match="drain\\(\\) called while the reader runs"):
            u.drain()


def test_drain_drops_stale_bytes_and_the_partial_buffer(port, monkeypatch):
    monkeypatch.setattr(rig.uart, "time", time)          # drain() loops on the real clock
    with SerialUart("/dev/x") as u:
        u._buf = b"half a li"
        port[0].feed(0.0, b"old image output\n")
        u.drain()
        assert u._buf == b"" and not port[0].script
        port[0].feed(0.0, b"ne\nnew\n")
        u.start()
        assert [l.text for l in collect(u, 2)] == ["ne", "new"]


def test_stop_without_start_returns_nothing(port):
    with SerialUart("/dev/x") as u:
        assert u.poll() == [] and u.stop() == []


# -- line length cap --------------------------------------------------------

def run_until_consumed(port, u, timeout=5.0):
    """Start the reader, poll until the fake port is empty, stop; all lines."""
    u.start()
    got, t_end = [], time.monotonic() + timeout
    while port[0].script and time.monotonic() < t_end:
        got += u.poll()
        time.sleep(0.001)
    return got + u.stop()


def test_line_cap_constants():
    assert MAX_LINE_BYTES == 4096
    assert (CUT_MARKER, CUT_PREFIX) == (" [cut]", "[cut] ")


def test_line_of_exactly_max_bytes_is_not_cut(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"a" * MAX_LINE_BYTES + b"\n" + b"b" * (MAX_LINE_BYTES + 1) + b"\n")
        got = run_until_consumed(port, u)
    assert [g.text for g in got] == ["a" * MAX_LINE_BYTES,
                                     "b" * MAX_LINE_BYTES + CUT_MARKER, CUT_PREFIX + "b"]


def test_megabyte_without_newline_stays_bounded_and_is_cut_into_marked_pieces(port):
    total = 1_000_000
    data = b"x" * total
    with SerialUart("/dev/x") as u:
        for i in range(0, total, 1024):
            port[0].feed(101.0, data[i:i + 1024])
        seen, split = [], u._split

        def spy(*a):                                 # buffer before and after each split
            seen.append(len(u._buf))
            split(*a)
            seen.append(len(u._buf))

        u._split = spy
        got = run_until_consumed(port, u)
    assert max(seen) <= MAX_LINE_BYTES + max(port[0].reads)
    assert max(seen[1::2]) <= MAX_LINE_BYTES          # what stays between reads
    n, rest = divmod(total, MAX_LINE_BYTES)           # 244 full pieces, 576 bytes left
    assert len(got) == n + 1
    assert got[0].text == "x" * MAX_LINE_BYTES + CUT_MARKER
    assert all(g.text == CUT_PREFIX + "x" * MAX_LINE_BYTES + CUT_MARKER for g in got[1:n])
    assert got[n].text == CUT_PREFIX + "x" * rest     # tail flushed by stop()
    assert all(control_event(g.text) is None for g in got)


def test_control_word_after_a_cut_line_is_detected(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"z" * 5000 + b"\r\n\r\n!rig,start\r\n")
        got = run_until_consumed(port, u)
    assert [g.text for g in got] == ["z" * MAX_LINE_BYTES + CUT_MARKER,
                                     CUT_PREFIX + "z" * (5000 - MAX_LINE_BYTES), "!rig,start"]
    assert [control_event(g.text) for g in got] == [None, None, "start"]


def test_continuation_of_a_cut_line_is_never_an_event(port):
    """A cut that lands right before a control word must not turn the tail of
    a long line into a full line: 'qqq...!rig,start' is ordinary output."""
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"q" * MAX_LINE_BYTES + b"!rig,start\r\n!rig,end\r\n")
        got = run_until_consumed(port, u)
    assert [g.text for g in got] == ["q" * MAX_LINE_BYTES + CUT_MARKER,
                                     CUT_PREFIX + "!rig,start", "!rig,end"]
    assert [control_event(g.text) for g in got] == [None, None, "end"]


def test_stop_caps_and_marks_the_unterminated_tail(port):
    with SerialUart("/dev/x") as u:
        u.start()
        u._buf = b"y" * 5000          # the idle reader never touches _buf on an empty read
        got = u.stop()
    assert [g.text for g in got] == ["y" * MAX_LINE_BYTES + CUT_MARKER,
                                     CUT_PREFIX + "y" * (5000 - MAX_LINE_BYTES)]


# -- review focus: flood, garbage, partial last line --------------------------

def test_flood_every_line_kept_and_events_found(port):
    lines = [f"dbg,{i},{'x' * 60}" for i in range(5000)]
    lines.insert(2500, "!rig,start")
    payload = ("\r\n".join(lines) + "\r\n").encode()
    with SerialUart("/dev/x") as u:
        for i in range(0, len(payload), 333):
            port[0].feed(101.0 + i / 1e6, payload[i:i + 333])
        got = run_until_consumed(port, u)
    assert [g.text for g in got] == lines
    assert [control_event(g.text) for g in got].count("start") == 1


def test_garbage_bytes_never_raise_or_trigger(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"\xff\xfe\x00!rig,st\x80art\r\n")
        port[0].feed(101.1, b"\x00\x00!rig,start\x00\r\n")
        got = run_until_consumed(port, u)
    assert len(got) == 2
    assert control_event(got[0].text) is None
    # NUL bytes are control characters: clean() drops them, the rest is exact
    assert control_event(got[1].text) == "start"


def test_partial_last_line_returned_by_stop(port):
    with SerialUart("/dev/x") as u:
        port[0].feed(101.0, b"boot,a\r\nhalf a li")
        got = run_until_consumed(port, u)
    assert [g.text for g in got] == ["boot,a", "half a li"]


@pytest.mark.parametrize("line,ok", [
    ("boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes", True),
    ("\r\nboot,fw,chip=rp2040,sys_clk_khz=125000\r", True),
    ("boot,stage2", False),
    ("boot,fw,chip=rp2350", False),
    ("boot,fw,chip=rp2350,sys_clk_khz=fast", False),
    ("boot,,chip=rp2350,sys_clk_khz=150000", False),
    ("reboot,fw,chip=rp2350,sys_clk_khz=150000", False),
])
def test_is_boot_record_matches_what_parse_banner_reads(line, ok):
    assert rig.uart.is_boot_record(line) is ok
    if ok:
        parse_banner([line, "spec,config=c,signals=none"])
