"""Session: the §4.3 event table and pending cuts (§6) with synthetic UART
lines and meter reads -- no backend, no sleeping."""
import csv
import dataclasses
import datetime as dt
import logging
import math

import numpy as np
import pytest

from rig.backends import Block
from rig.check import stream_gap_problem
from rig.manifest import Manifest
from rig.registry import RigEntry
from rig.results import UartCsv, iso_ms
from rig.session import (BOOT_BANNER_S, DONE, DRAIN, MAX_EVENTS_IN_META, MAX_WARNINGS_IN_META,
                         MEASURING, WAIT, WARN_LOG_EVERY, WARN_LOG_FIRST, RunError, Session,
                         check_spec, max_samples)
from rig.signals import DT_S, SAMPLE_RATE_HZ
from rig.sync import tx_time_s
from rig.trace import TraceWriter, open_trace
from rig.uart import CONTROL_END, CONTROL_START, FirmwareSpec, UartLine

ENTRY = RigEntry("rig-f", "rp2350", "P", "K", 1,
                 {f"d{n}": f"GP{n + 2}" for n in range(8)}, backend="fake")
MANIFEST = Manifest(elf="fw.elf", git_sha="abc", config_id="c", dut="rp2350",
                    rig_id=None, max_duration_s=10.0, timeout_s=60)
BOOT = "boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes"
SPEC = "spec,config=c,signals=0|1"
O = 100.0                    # monotonic time of PPK2 sample 0
WALL = 1_791_000_000.0       # wall clock minus monotonic clock
BLOCK = 1000                 # samples per meter read (10 ms)
CUT_WAIT = 1.0
DEADLINE = O + 5.0           # t0 + timeout_s on the monotonic clock
TX_START, TX_END = tx_time_s(CONTROL_START), tx_time_s(CONTROL_END)
LOOKALIKES = ["x!rig,start", "!rig,start,1", "!rig,started", "!RIG,START",
              "log: !rig,end", "!rig, end"]


def L(text, t):
    return UartLine(text, t, WALL + t)


def at(sample):
    """Monotonic time at which PPK2 sample `sample` was taken."""
    return O + sample * DT_S


class Stream:
    """Synthetic PPK2 reads: sample i carries the current value i. Read k ends
    at sample (k+1)*BLOCK and is stamped latency(k) after its last sample; the
    session only sees it `lag` s after the stamp (the fetch queue)."""

    def __init__(self, lag=0.12, latency=lambda k: 0.0 if k % 5 == 0 else 0.003):
        self.k, self.lag, self.latency = 0, lag, latency

    def due(self, now):
        out = []
        while True:
            n_total = (self.k + 1) * BLOCK
            t_read = at(n_total) + self.latency(self.k)
            if t_read + self.lag > now:
                return out
            first = n_total - BLOCK
            out.append(Block(np.arange(first, n_total, dtype=np.float32),
                             np.zeros(BLOCK, np.uint8), t_read, n_total))
            self.k += 1


class LossyStream:
    """Reads every 10 ms, stamped 0.3 ms after their last sample; a read due
    in [loss_from, loss_to) delivers 1 sample instead of BLOCK, the rest of
    its samples is lost (USB). Sample i carries the current value i of the
    delivered stream."""

    def __init__(self, loss_from, loss_to, lag=0.12):
        self.k, self.n, self.lag, self.loss = 0, 0, lag, (loss_from, loss_to)

    def due(self, now):
        out = []
        while True:
            t_nominal = O + (self.k + 1) * BLOCK * DT_S
            t_read = t_nominal + 0.0003
            if t_read + self.lag > now:
                return out
            c = 1 if self.loss[0] <= t_nominal < self.loss[1] else BLOCK
            first, self.n = self.n, self.n + c
            out.append(Block(np.arange(first, self.n, dtype=np.float32),
                             np.zeros(c, np.uint8), t_read, self.n))
            self.k += 1


def make(tmp_path, pre_start_s=2.0, deadline=math.inf, new_writer=None, **manifest):
    s = Session(dataclasses.replace(MANIFEST, **manifest), ENTRY,
                UartCsv(tmp_path / "uart.csv"), logging.getLogger("test-session"),
                new_writer or (lambda: TraceWriter(tmp_path)), pre_start_s=pre_start_s,
                sync_window_s=2.0, deadline=deadline, wall_minus_mono=WALL)
    s.t_flash = O + 0.05
    return s


def drive(s, stream, lines, until, now=O, step=0.01):
    """Virtual clock in rig-run's pump order: due meter reads, then the UART
    lines whose delivery time passed (a line, or (deliver_at, line) for one
    read late), then resolve."""
    queue = sorted(((x if isinstance(x, tuple) else (x.t_mono, x)) for x in lines),
                   key=lambda p: p[0])
    while now <= until:
        s.add_blocks(stream.due(now))
        while queue and queue[0][0] <= now:
            s.handle_line(queue.pop(0)[1])
        s.resolve(now, CUT_WAIT)
        now += step
    return s


def banner(t, spec=SPEC):
    return [L(BOOT, t), L(spec, t + 0.001)]


def rows(s, tmp_path):
    s.uart_csv.close()
    with (tmp_path / "uart.csv").open(newline="") as fh:
        return list(csv.DictReader(fh))


# -- pending cuts (§6) ----------------------------------------------------

def test_cuts_are_exact_under_delivery_lag(tmp_path):
    s = make(tmp_path)
    lines = banner(O + 0.1) + [L(CONTROL_START, at(50_000) + TX_START), L("hello", O + 0.7),
                               L(CONTROL_END, at(100_000) + TX_END), L("bye", O + 1.3)]
    drive(s, Stream(lag=0.12), lines, O + 1.5)
    assert s.state == DONE and s.end_reason == "end"
    assert s.start_sample == 50_000 and s.writer.n == 50_000
    s.writer.close()
    cur, _, notes = open_trace(tmp_path)
    assert notes == [] and cur[0] == 50_000 and cur[-1] == 99_999
    assert [(r["phase"], r["line"], r["event"]) for r in rows(s, tmp_path)] == [
        ("pre", BOOT, ""), ("pre", SPEC, ""), ("pre", CONTROL_START, "start"),
        ("measure", "hello", ""), ("measure", CONTROL_END, "end"), ("post", "bye", "")]
    m = s.meta()
    assert m["start_sample"] == 50_000 and m["duration_s"] == 0.5 and m["end_reason"] == "end"
    assert m["events_total"] == 2 and [e["action"] for e in m["events"]] == ["start", "end"]
    t0 = dt.datetime.fromisoformat(m["measurement_start"]).timestamp()
    assert t0 == pytest.approx(WALL + at(50_000), abs=0.002)
    assert abs(m["stream_gap_ms"]) < 1e-6


def test_start_cut_is_pending_until_a_later_read_arrives(tmp_path):
    s = make(tmp_path)
    stream = Stream()
    t_start = at(50_000) + TX_START
    drive(s, stream, banner(O + 0.1) + [L(CONTROL_START, t_start)], t_start + 0.05)
    assert s.state == MEASURING and s.start_sample is None       # reads lag 0.12 s
    s.add_blocks(stream.due(t_start + 0.2))
    s.resolve(t_start + 0.2, CUT_WAIT)
    assert s.start_sample == 50_000


def test_max_duration_is_sample_exact(tmp_path):
    s = make(tmp_path, max_duration_s=0.3)
    drive(s, Stream(), banner(O + 0.1) + [L(CONTROL_START, at(50_000) + TX_START),
                                          L("late", O + 1.2)], O + 1.5)
    assert s.state == DONE and s.end_reason == "max_duration" and s.writer.n == 30_000
    s.writer.close()
    cur, _, _ = open_trace(tmp_path)
    assert cur[0] == 50_000 and cur[-1] == 79_999
    assert rows(s, tmp_path)[-1]["phase"] == "post"


def test_end_beyond_the_limit_ends_by_max_duration(tmp_path):
    """The end line arrives before the lagging samples reach max_duration, but
    its sample lies beyond the limit: the smaller index wins and names it."""
    s = make(tmp_path, max_duration_s=0.3)
    drive(s, Stream(lag=0.12), banner(O + 0.1) + [L(CONTROL_START, at(50_000) + TX_START),
                                                  L(CONTROL_END, at(81_000) + TX_END)], O + 1.5)
    assert s.end_reason == "max_duration" and s.writer.n == 30_000
    assert [r["event"] for r in rows(s, tmp_path) if r["line"] == CONTROL_END] == ["end"]


def test_start_older_than_the_pre_start_ring_is_clamped(tmp_path):
    s = make(tmp_path, pre_start_s=0.01)
    t_start = at(50_000) + TX_START
    late = (t_start + 0.3, L(CONTROL_START, t_start))       # read 0.3 s after its stamp
    drive(s, Stream(lag=0.0), banner(O + 0.1) + [late], t_start + 0.4)
    assert s.start_cut_clamped_ms > 250
    assert s.start_sample > 50_000
    s.writer.close()
    cur, _, _ = open_trace(tmp_path)
    assert cur[0] == s.start_sample
    assert s.meta()["start_cut_clamped_ms"] == s.start_cut_clamped_ms


def test_end_cut_waits_at_most_cut_wait_then_clamps(tmp_path):
    """The meter stops delivering right after the end line: after CUT_WAIT
    the end cut clamps to what arrived and records by how much."""
    s = make(tmp_path)
    t = at(90_000) + 0.05
    drive(s, Stream(), banner(O + 0.1) + [L(CONTROL_START, at(50_000) + TX_START),
                                          L(CONTROL_END, at(90_000) + TX_END)], t)
    assert s.state == DRAIN
    n = s.writer.n
    s.resolve(t + 0.5, CUT_WAIT)                 # no more reads: only the clock moves
    assert s.state == DRAIN
    s.resolve(t + CUT_WAIT + 0.1, CUT_WAIT)
    assert s.state == DONE and s.end_reason == "end" and s.writer.n == n
    assert s.end_cut_clamped_ms == pytest.approx((40_000 - n) * DT_S * 1e3, abs=0.02)


def test_wall_clock_backstop_ends_with_what_arrived(tmp_path):
    s = make(tmp_path, max_duration_s=0.3)
    drive(s, Stream(), banner(O + 0.1) + [L(CONTROL_START, at(50_000) + TX_START)], O + 0.7)
    n = s.writer.n
    assert s.state == MEASURING and 0 < n < 30_000
    s.end_by_wall_clock()
    assert s.state == DONE and s.end_reason == "max_duration" and s.ended_by_wall_clock
    assert s.writer.n == n and s.meta()["ended_by_wall_clock"] is True


# -- stream gap at the real end of the span (§6) ---------------------------

# 3 s of the stream lost from O + 4 s on: 1 sample per read instead of 1000.
LOSS = (O + 4.0, O + 7.0)
GAP_MS = 3000.0 - 300 * DT_S * 1e3          # lost duration minus the 300 delivered samples


def test_stream_gap_is_evaluated_at_the_end_event(tmp_path):
    """The end cut maps from the end line's stamp; the offset there includes
    the loss. A time rebuilt from the received sample count lies 3 s early,
    where the lower envelope still sees the reads from before the loss."""
    s = make(tmp_path)
    lines = banner(O + 0.1) + [L(CONTROL_START, O + 0.5), L(CONTROL_END, O + 9.0)]
    drive(s, LossyStream(*LOSS), lines, O + 9.5)
    assert s.state == DONE and s.end_reason == "end"
    assert s.stream_gap_ms == pytest.approx(GAP_MS, abs=15)
    assert "lost samples" in stream_gap_problem(s.meta())


def test_stream_gap_at_max_duration_uses_the_read_of_the_last_sample(tmp_path):
    """max_duration_s reached ~2 s after the loss ended: the read that
    delivered the n_max-th sample sees the loss."""
    s = make(tmp_path, max_duration_s=5.52)
    drive(s, LossyStream(*LOSS), banner(O + 0.1) + [L(CONTROL_START, O + 0.5)], O + 9.5)
    assert s.state == DONE and s.end_reason == "max_duration" and s.writer.n == 552_000
    assert s.stream_gap_ms == pytest.approx(GAP_MS, abs=15)
    assert "lost samples" in stream_gap_problem(s.meta())


def test_stream_gap_at_the_wall_clock_backstop_uses_the_latest_read(tmp_path):
    s = make(tmp_path, max_duration_s=5.52)
    drive(s, LossyStream(*LOSS), banner(O + 0.1) + [L(CONTROL_START, O + 0.5)],
          O + 0.5 + 5.52 + 2.0)
    assert s.state == MEASURING
    s.end_by_wall_clock()
    assert s.ended_by_wall_clock and s.stream_gap_ms > 1000
    assert "lost samples" in stream_gap_problem(s.meta())


@pytest.mark.parametrize("seconds,n", [(0.000016, 1), (0.00001, 1), (0.7, 70_000),
                                       (120, 12_000_000), (14400, 1_440_000_000),
                                       (0.000019999999, 1), (0.00002999999999, 2),
                                       (math.nextafter(0.7, 0), 69_999),
                                       (math.nextafter(14400.0, 0), 1_439_999_999)])
def test_n_max_never_exceeds_max_duration(tmp_path, seconds, n):
    assert make(tmp_path, max_duration_s=seconds).n_max == n


def test_max_samples_is_exact_around_whole_sample_counts():
    for k in range(2, 2000):
        x = k / SAMPLE_RATE_HZ
        assert max_samples(x) == k and max_samples(math.nextafter(x, 0)) == k - 1


def test_boot_mode_cut_lands_on_t_on(tmp_path):
    s = make(tmp_path, start="boot", max_duration_s=0.2)
    stream = Stream()
    drive(s, stream, banner(O + 0.1), O + 0.3)
    assert s.banner_ok
    s.begin_at(at(40_000))
    drive(s, stream, [], O + 1.0, now=O + 0.3)
    assert s.state == DONE and s.start_sample == 40_000 and s.writer.n == 20_000


@pytest.mark.parametrize("spec,ok", [(SPEC, True), ("spec,config=other,signals=0", False)])
def test_boot_mode_banner_after_the_span_is_still_validated(tmp_path, spec, ok):
    """§5.2: the span may end before the measured banner arrives; rig-run keeps
    reading UART until t_on + BOOT_BANNER_S, so the session must still parse
    a fresh banner in DRAIN/DONE (rows stay 'post')."""
    s = make(tmp_path, start="boot", max_duration_s=0.2)
    stream = Stream()
    drive(s, stream, banner(O + 0.1), O + 0.3)
    s.begin_at(at(40_000))
    drive(s, stream, [], O + 1.0, now=O + 0.3)
    assert s.state == DONE and s.end_reason == "max_duration" and not s.measured_banner_ok
    s.handle_line(L("tail of the cut run", at(40_000) - 0.01))    # before t_on: never parsed
    s.handle_line(L(BOOT, O + 1.01))
    if ok:
        s.handle_line(L(spec, O + 1.02))
        assert s.measured_banner_ok and s.reboots == 0 and s.warnings == []
    else:
        with pytest.raises(RunError, match="invalid banner"):
            s.handle_line(L(spec, O + 1.02))
        assert not s.measured_banner_ok
    assert s.state == DONE
    assert [r["phase"] for r in rows(s, tmp_path)][-3:] == ["post", "post", "post"]


def test_boot_mode_early_end_without_banner_leaves_it_pending(tmp_path):
    """`end` counts from t_on on with or without a measured banner; the
    banner is then still outstanding (rig-run's tail decides)."""
    s = make(tmp_path, start="boot")
    stream = Stream()
    drive(s, stream, banner(O + 0.1), O + 0.3)
    s.begin_at(at(40_000))
    drive(s, stream, [L(CONTROL_END, at(60_000) + TX_END)], O + 1.0, now=O + 0.3)
    assert s.state == DONE and s.end_reason == "end" and not s.measured_banner_ok
    for i, text in enumerate([BOOT, SPEC]):
        s.handle_line(L(text, O + 1.01 + i * 0.01))
    assert s.measured_banner_ok


def test_boot_mode_begin_at_does_no_file_io(tmp_path):
    """§5.2: t_on is taken right before power_on(); the trace files are
    created before it (prepare_writer), begin_at only records state."""
    made = []

    def new_writer():
        made.append(1)
        return TraceWriter(tmp_path)
    s = make(tmp_path, start="boot", new_writer=new_writer)
    for line in banner(O + 0.1):
        s.handle_line(line)
    s.prepare_writer()
    assert made == [1] and s.state == WAIT
    s.begin_at(O + 0.5)
    assert made == [1] and s.state == MEASURING


def _measured_banner(s, t_spec):
    s.handle_line(L(BOOT, t_spec - 0.001))
    s.handle_line(L(SPEC, t_spec))


@pytest.mark.parametrize("delta,ok", [(-0.001, True), (0.0, True), (0.001, False)])
def test_boot_mode_measured_banner_bound_while_measuring(tmp_path, delta, ok):
    """§5.2/§4.3: the banner's stamp decides, not when it was read: a spec
    stamped after t_on + BOOT_BANNER_S never validates (rig-run then fails
    the job with the boot-banner error)."""
    s = make(tmp_path, start="boot")
    for line in banner(O + 0.1):
        s.handle_line(line)
    t_on = O + 0.5
    s.begin_at(t_on)
    _measured_banner(s, t_on + BOOT_BANNER_S + delta)
    assert s.measured_banner_ok is ok and s.state == MEASURING
    last = rows(s, tmp_path)[-1]
    assert (last["phase"], last["line"]) == ("measure", SPEC)
    assert last["event"] == ("" if ok else "ignored:after BOOT_BANNER_S")


@pytest.mark.parametrize("delta,ok", [(-0.001, True), (0.0, True), (0.001, False)])
def test_boot_mode_measured_banner_bound_after_a_short_span(tmp_path, delta, ok):
    s = make(tmp_path, start="boot", max_duration_s=0.2)
    stream = Stream()
    drive(s, stream, banner(O + 0.1), O + 0.3)
    t_on = at(40_000)
    s.begin_at(t_on)
    drive(s, stream, [], O + 1.0, now=O + 0.3)
    assert s.state == DONE and not s.measured_banner_ok
    _measured_banner(s, t_on + BOOT_BANNER_S + delta)
    assert s.measured_banner_ok is ok
    last = rows(s, tmp_path)[-1]
    assert (last["phase"], last["line"]) == ("post", SPEC)
    assert last["event"] == ("" if ok else "ignored:after BOOT_BANNER_S")


# -- §4.3 table -----------------------------------------------------------

def test_lines_before_t_flash_are_never_parsed(tmp_path):
    s = make(tmp_path)
    for text in (BOOT, SPEC, CONTROL_START, CONTROL_END):
        s.handle_line(L(text, O + 0.01))                # before t_flash = O + 0.05
    s.handle_line(L(CONTROL_START, O + 0.06))           # after the flash, no fresh boot yet
    assert s.state == WAIT and not s.banner_ok
    assert [(r["phase"], r["event"]) for r in rows(s, tmp_path)] == [
        ("preflash", ""), ("preflash", ""), ("preflash", "ignored:before flash"),
        ("preflash", "ignored:before flash"), ("pre", "ignored:no fresh boot")]


def test_spec_and_start_in_one_read_start_the_measurement(tmp_path):
    s = make(tmp_path)
    for line in (L(BOOT, O + 0.2), L(SPEC, O + 0.2), L(CONTROL_START, O + 0.2)):
        s.handle_line(line)
    assert s.state == MEASURING and s.spec.signals == frozenset({0, 1})


@pytest.mark.parametrize("delta,accepted", [(-0.001, True), (0.0, True), (0.001, False)])
def test_start_is_accepted_only_up_to_the_deadline(tmp_path, delta, accepted):
    """§4.3: the start's own stamp decides, not when the line was read."""
    s = make(tmp_path, deadline=DEADLINE)
    for line in banner(DEADLINE - 0.5):
        s.handle_line(line)
    start = L(CONTROL_START, DEADLINE + delta)
    if accepted:
        s.handle_line(start)
        assert s.state == MEASURING
        assert rows(s, tmp_path)[-1]["event"] == "start"
    else:
        with pytest.raises(RunError, match="no measurement start within timeout_s=60"):
            s.handle_line(start)
        assert s.state == WAIT and s.writer is None
        assert rows(s, tmp_path)[-1]["event"] == "ignored:after timeout"


@pytest.mark.parametrize("delta,accepted", [(-0.001, True), (0.0, True), (0.001, False)])
def test_boot_mode_t_on_is_accepted_only_up_to_the_deadline(tmp_path, delta, accepted):
    """§5.2: timeout_s covers everything up to t_on."""
    s = make(tmp_path, start="boot", deadline=DEADLINE)
    for line in banner(O + 0.1):
        s.handle_line(line)
    if accepted:
        s.begin_at(DEADLINE + delta)
        assert s.state == MEASURING and s.t_on == DEADLINE + delta
    else:
        with pytest.raises(RunError, match="timeout_s=60 exhausted during boot power cycle"):
            s.begin_at(DEADLINE + delta)
        assert s.state == WAIT and s.t_on is None and s.writer is None


@pytest.mark.parametrize("lines,msg,event", [
    ([BOOT, CONTROL_START], "start before a valid spec line", "error:start before spec"),
    ([BOOT, SPEC, CONTROL_END], "end before start", "error:end before start"),
])
def test_protocol_errors_fail_at_once(tmp_path, lines, msg, event):
    s = make(tmp_path)
    with pytest.raises(RunError, match=msg):
        for i, text in enumerate(lines):
            s.handle_line(L(text, O + 0.1 + i * 0.01))
    assert rows(s, tmp_path)[-1]["event"] == event


@pytest.mark.parametrize("boot,spec,msg", [
    ("boot,fw,chip=rp2040,sys_clk_khz=125000,dwt_cyccnt=no", SPEC, "invalid banner.*rp2040"),
    (BOOT, "spec,config=other,signals=0", "invalid banner.*config other"),
    (BOOT, "err,signals,range", "invalid banner.*rejected its signal config"),
    (BOOT, "spec,config=c,chan=D0:window", "older rig_marker"),
    (BOOT, "spec,signals=0|1", "invalid banner.*no config="),
    (BOOT, "spec,config=c,signals=0|1,signals=none", "invalid banner.*duplicate key signals="),
    (BOOT + ",chip=rp2040", SPEC, "invalid banner.*duplicate key chip="),
])
def test_invalid_fresh_banner_fails_at_once(tmp_path, boot, spec, msg):
    s = make(tmp_path)
    s.handle_line(L(boot, O + 0.1))
    with pytest.raises(RunError, match=msg):
        s.handle_line(L(spec, O + 0.11))


def test_while_measuring_duplicate_start_and_reboot_only_warn(tmp_path):
    s = make(tmp_path)
    for i, text in enumerate([BOOT, SPEC, CONTROL_START, CONTROL_START, BOOT,
                              "spec,config=other,signals=0"]):
        s.handle_line(L(text, O + 0.1 + i * 0.01))
    assert s.state == MEASURING and s.reboots == 1 and s.spec.config == "c"
    assert any("duplicate start" in w for w in s.warnings)
    assert any("reset" in w for w in s.warnings) and any("invalid" in w for w in s.warnings)
    assert [r["event"] for r in rows(s, tmp_path)] == [
        "", "", "start", "ignored:duplicate start", "reboot", ""]


def test_lookalikes_are_ordinary_output(tmp_path):
    s = make(tmp_path)
    for line in banner(O + 0.1):
        s.handle_line(line)
    for text in LOOKALIKES:
        s.handle_line(L(text, O + 0.2))
    assert s.state == WAIT and s.events_total == 0
    assert [r["line"] for r in rows(s, tmp_path)][2:] == LOOKALIKES


def test_empty_lines_are_skipped(tmp_path):
    s = make(tmp_path)
    for text in ("", "\r", "  ", "\x00"):
        s.handle_line(L(text, O + 0.1))
    assert rows(s, tmp_path) == []


def test_boot_mode_events(tmp_path):
    s = make(tmp_path, start="boot")
    for i, text in enumerate([BOOT, SPEC, CONTROL_START, CONTROL_END]):   # unmeasured run
        s.handle_line(L(text, O + 0.1 + i * 0.01))
    assert s.banner_ok and s.state == WAIT
    t_on = O + 0.5
    s.begin_at(t_on)
    s.handle_line(L("tail of the cut run", t_on - 0.01))                 # stamped before t_on
    for i, text in enumerate([BOOT, SPEC, CONTROL_START, CONTROL_END]):   # measured cold boot
        s.handle_line(L(text, t_on + 0.1 + i * 0.01))
    assert s.measured_banner_ok and s.reboots == 0 and s.warnings == []
    assert s.state == DRAIN
    assert [(r["phase"], r["event"]) for r in rows(s, tmp_path)] == [
        ("pre", ""), ("pre", ""), ("pre", "ignored:before measurement"),
        ("pre", "ignored:before measurement"), ("pre", ""),
        ("measure", ""), ("measure", ""), ("measure", "ignored:boot mode"), ("measure", "end")]


def test_boot_mode_invalid_measured_banner_fails(tmp_path):
    s = make(tmp_path, start="boot")
    for line in banner(O + 0.1):
        s.handle_line(line)
    s.begin_at(O + 0.5)
    s.handle_line(L(BOOT, O + 0.6))
    with pytest.raises(RunError, match="invalid banner"):
        s.handle_line(L("spec,config=other,signals=0", O + 0.61))


def test_lines_after_an_error_are_post(tmp_path):
    s = make(tmp_path)
    s.closed = True
    s.handle_line(L(BOOT, O + 0.1))
    s.handle_line(L(CONTROL_START, O + 0.2))
    s.handle_line(L(CONTROL_START, O + 0.01))         # stamped before t_flash: still preflash
    assert s.state == WAIT
    assert [(r["phase"], r["event"]) for r in rows(s, tmp_path)] == [
        ("post", ""), ("post", ""), ("preflash", "ignored:before flash")]


def test_meta_caps_events(tmp_path):
    s = make(tmp_path)
    for _ in range(MAX_EVENTS_IN_META + 50):
        s.handle_line(L(CONTROL_START, O + 0.01))
    m = s.meta()
    assert m["events_total"] == MAX_EVENTS_IN_META + 50
    assert len(m["events"]) == MAX_EVENTS_IN_META
    assert m["events"][0] == {"t": iso_ms(WALL + O + 0.01), "phase": "preflash",
                              "line": CONTROL_START, "action": "ignored:before flash"}


def test_warning_flood_stays_bounded(tmp_path, caplog):
    """A firmware that prints !rig,start in a loop: meta, memory and run.log
    stay bounded, the counter stays exact."""
    s = make(tmp_path)
    for i, text in enumerate([BOOT, SPEC, CONTROL_START]):
        s.handle_line(L(text, O + 0.1 + i * 0.01))
    n = 100_000
    with caplog.at_level(logging.WARNING, logger="test-session"):
        for _ in range(n):
            s.handle_line(L(CONTROL_START, O + 0.2))
    s.uart_csv.close()
    m = s.meta()
    assert s.warning_counts["duplicate start"] == n and s.warnings_total == n
    assert m["warnings_total"] == n
    assert m["warnings"] == ["duplicate start ignored (measurement already running)"]
    assert m["events_total"] == n + 1 and len(m["events"]) == MAX_EVENTS_IN_META
    logged = [r.getMessage() for r in caplog.records if "duplicate start" in r.getMessage()]
    assert len(logged) == WARN_LOG_FIRST + n // WARN_LOG_EVERY          # 10 + 100
    assert f"{n} times" in logged[-1]


def test_warnings_in_meta_are_distinct_and_capped(tmp_path):
    s = make(tmp_path)
    extra = 10
    for i in range(MAX_WARNINGS_IN_META + extra):
        for _ in range(2):                                   # each message twice
            s._warn("end cut clamped", f"end cut clamped by {i}.0 ms")
    m = s.meta()
    assert m["warnings"] == [f"end cut clamped by {i}.0 ms" for i in range(MAX_WARNINGS_IN_META)]
    assert m["warnings_total"] == 2 * (MAX_WARNINGS_IN_META + extra)
    assert s.warning_counts == {"end cut clamped": 2 * (MAX_WARNINGS_IN_META + extra)}


# -- check_spec -----------------------------------------------------------

def _spec(**kw):
    base = dict(name="fw", chip="rp2350", sys_clk_khz=150000, dwt_cyccnt=True,
                signals=frozenset({0, 7}), fields={}, config="c")
    return FirmwareSpec(**{**base, **kw})


@pytest.mark.parametrize("kw,msg", [
    ({"chip": "rp2040"}, "chip rp2040"),
    ({"config": "other"}, "config other"),
    ({"sys_clk_khz": 200000}, "sys_clk 200000"),
])
def test_check_spec_rejects(kw, msg):
    with pytest.raises(RunError, match=msg):
        check_spec(_spec(**kw), MANIFEST, ENTRY)


def test_check_spec_signal_outside_logic_map():
    entry = dataclasses.replace(ENTRY, logic_map={"d0": "GP2"})
    with pytest.raises(RunError, match="signal 7.*D7"):
        check_spec(_spec(), MANIFEST, entry)


def test_check_spec_accepts_an_empty_logic_map():
    check_spec(_spec(), MANIFEST, dataclasses.replace(ENTRY, logic_map={}))


def test_firmware_spec_requires_config():
    """config= is mandatory (parse_banner refuses a spec line without it)."""
    with pytest.raises(TypeError):
        FirmwareSpec(name="fw", chip="rp2350", sys_clk_khz=150000, dwt_cyccnt=True,
                     signals=frozenset(), fields={})


# -- application output that looks like a record (INTERFACE.md §3) ----------

APP_LOOKALIKES = ["err,i2c,nack", "spec,sensor=ok", "boot,stage2", "err,signals",
                  "boot,fw,chip=rp2350", "boot,fw,chip=rp2350,sys_clk_khz=fast"]


def _unaffected(s, before):
    assert (s.state, s.banner_ok, s.spec, s.reboots, s.warnings, s.events_total) == before


@pytest.mark.parametrize("text", APP_LOOKALIKES)
def test_record_lookalikes_while_waiting_are_output(tmp_path, text):
    """Only `!rig,` lines are reserved: after the banner, err/spec/boot-like
    application lines are logged and change nothing (start still accepted)."""
    s = make(tmp_path)
    for line in banner(O + 0.1):
        s.handle_line(line)
    before = (s.state, s.banner_ok, s.spec, s.reboots, list(s.warnings), s.events_total)
    s.handle_line(L(text, O + 0.2))
    _unaffected(s, before)
    s.handle_line(L(CONTROL_START, O + 0.3))
    assert s.state == MEASURING
    assert [(r["phase"], r["line"], r["event"]) for r in rows(s, tmp_path)][2:] == [
        ("pre", text, ""), ("pre", CONTROL_START, "start")]


@pytest.mark.parametrize("text", APP_LOOKALIKES)
def test_record_lookalikes_while_measuring_are_output(tmp_path, text):
    s = make(tmp_path)
    for i, t in enumerate([BOOT, SPEC, CONTROL_START]):
        s.handle_line(L(t, O + 0.1 + i * 0.01))
    before = (s.state, s.banner_ok, s.spec, s.reboots, list(s.warnings), s.events_total)
    s.handle_line(L(text, O + 0.2))
    _unaffected(s, before)
    assert rows(s, tmp_path)[-1] == {"phase": "measure", "t": iso_ms(WALL + O + 0.2),
                                     "line": text, "event": ""}


def test_record_lookalike_between_boot_and_spec_keeps_the_spec_pending(tmp_path):
    """Non-record output right after a fresh boot: the banner's spec still counts."""
    s = make(tmp_path)
    for i, text in enumerate([BOOT, "err,i2c,nack", "boot,stage2", SPEC, "spec,sensor=ok",
                              CONTROL_START]):
        s.handle_line(L(text, O + 0.1 + i * 0.01))
    assert s.state == MEASURING and s.spec.config == "c"


def test_a_second_spec_after_the_banner_is_output(tmp_path):
    """Only the first spec/err after a fresh boot is the banner's."""
    s = make(tmp_path)
    for i, text in enumerate([BOOT, SPEC, "spec,config=other,signals=0", "err,signals,long"]):
        s.handle_line(L(text, O + 0.1 + i * 0.01))
    assert s.banner_ok and s.spec.config == "c" and s.state == WAIT


@pytest.mark.parametrize("text", APP_LOOKALIKES)
def test_boot_mode_record_lookalikes_after_the_span_are_output(tmp_path, text):
    """§5.2 tail: the span ended before the measured banner; application output
    in the tail neither fails the job nor resets the pending banner."""
    s = make(tmp_path, start="boot", max_duration_s=0.2)
    stream = Stream()
    drive(s, stream, banner(O + 0.1), O + 0.3)
    s.begin_at(at(40_000))
    drive(s, stream, [], O + 1.0, now=O + 0.3)
    assert s.state == DONE and not s.measured_banner_ok
    s.handle_line(L(text, O + 1.01))                  # application output before the boot
    assert not s.measured_banner_ok and s.reboots == 0 and s.warnings == []
    s.handle_line(L(BOOT, O + 1.02))
    s.handle_line(L(SPEC, O + 1.03))
    assert s.measured_banner_ok
    s.handle_line(L(text, O + 1.04))                  # ... and after the banner
    assert s.measured_banner_ok and s.reboots == 0 and s.warnings == [] and s.spec.config == "c"
    assert [r["phase"] for r in rows(s, tmp_path)][-4:] == ["post"] * 4
