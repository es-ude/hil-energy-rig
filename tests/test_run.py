"""rig-run end to end on the FakeBackend: both end paths, every fake mode,
cancel and signals in each state, cleanup order, preflight. Cut accuracy is
checked against the selftest span the fake plays between its start and end
lines. RIG_RUN_FAST shortens the fake's detect/flash to 50 ms each;
RIG_FAKE_FRAMES=20 keeps the span equal to synth.build_selftest_span()."""
import csv
import dataclasses
import errno
import logging
import os
import signal
import threading
import time
import types

import numpy as np
import pytest
import tomllib

from rig import run as RUN
from rig.channels import SCHEMA, read_channels_csv
from rig.devices import DeviceNotFound
from rig.fake import FakeBackend
from rig.flash import FlashTimeout
from rig.registry import RigEntry
from rig.results import UartCsv
from rig.signals import N_SIGNALS, SAMPLE_RATE_HZ, signal_name
from rig.synth import FRAMES, build_selftest_span
from rig.trace import TraceWriter, open_trace
from rig.uart import CONTROL_START, clean
from tests._elf import write_elf

ENTRY = RigEntry("rig-f", "rp2350", "P", "K", 1,
                 {f"d{n}": f"GP{n + 2}" for n in range(8)}, backend="fake")
REG = '''
[rig-f]
dut = "rp2350"
probe_serial = "P"
ppk2_serial = "K"
wiring = 1
backend = "fake"
'''
TOL = 100                    # samples = 1 ms: required cut accuracy on the fake
PHASES = ("preflash", "pre", "measure", "post")


def write_manifest(job, max_duration_s=10, timeout_s=5, start=None):
    (job / "manifest.toml").write_text(
        '[firmware]\nelf = "fw.elf"\ngit_sha = "abc"\nconfig_id = "c"\n'
        '[rig]\ndut = "rp2350"\n'
        f'[measurement]\nmax_duration_s = {max_duration_s}\ntimeout_s = {timeout_s}\n'
        + (f'start = "{start}"\n' if start else ""))


@pytest.fixture(autouse=True)
def fast(monkeypatch, tmp_path):
    monkeypatch.setattr(RUN, "SETTLE_S", 0.0)
    monkeypatch.setenv("RIG_RUN_FAST", "1")                 # fake detect/flash: 50 ms each
    monkeypatch.setenv("RIG_FAKE_FRAMES", str(FRAMES))     # span == build_selftest_span()
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    monkeypatch.delenv("RIG_FAKE_LAG_S", raising=False)
    monkeypatch.setenv("RIG_FAKE_OFF_LOG", str(tmp_path / "off.log"))


@pytest.fixture
def job(tmp_path):
    d = tmp_path / "job"
    d.mkdir()
    write_manifest(d)
    write_elf(d / "fw.elf")
    (d / "job.toml").write_text('job_id = "j1"\nsubmitter = "leo"\n')
    return d


@pytest.fixture
def reg(tmp_path):
    p = tmp_path / "rigs.toml"
    p.write_text(REG)
    return p


def run(job, backend=None, cancel=None):
    RUN.run_job(ENTRY, job, backend or FakeBackend(), logging.getLogger("t"), cancel)


def meta(job):
    return tomllib.loads((job / "results" / "meta.toml").read_text())


def uart_rows(job):
    with (job / "results" / "uart.csv").open(newline="") as fh:
        return list(csv.DictReader(fh))


def powered_off(tmp_path):
    p = tmp_path / "off.log"
    return p.exists() and "off rig-f" in p.read_text()


def first_rise(bits, n):
    ch = ((np.asarray(bits) >> n) & 1).astype(np.int8)
    return int(np.flatnonzero(np.diff(ch) > 0)[0] + 1)


def when_measuring(job, action, timeout=10.0):
    """Run `action` in a thread once rig-run wrote results/.measuring."""
    def watch():
        marker = job / "results" / ".measuring"
        end = time.monotonic() + timeout
        while not marker.exists() and time.monotonic() < end:
            time.sleep(0.01)
        action()
    th = threading.Thread(target=watch, daemon=True)
    th.start()
    return th


class Wrap:
    """FakeBackend with the meter, the flasher or the UART wrapped by a test double."""
    name = "fake"

    def __init__(self, meter=None, flasher=None, uart=None):
        self.inner = FakeBackend()
        self._meter, self._flasher, self._uart = meter, flasher, uart

    def health(self, entry):
        return self.inner.health(entry)

    def force_off(self, entry):
        return self.inner.force_off(entry)

    def meter(self, entry):
        m = self.inner.meter(entry)
        return self._meter(m) if self._meter else m

    def flasher(self, entry):
        f = self.inner.flasher(entry)
        return self._flasher(f) if self._flasher else f

    def uart(self, entry):
        u = self.inner.uart(entry)
        return self._uart(u) if self._uart else u


class MeterProxy:
    def __init__(self, inner):
        self._inner = inner

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, *exc):
        return self._inner.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class UartProxy(MeterProxy):
    """The same delegation for the UART; subclasses override poll()."""


class LateStart(UartProxy):
    """Restamps the firmware's start line 10 s later: after t0 + timeout_s."""

    def poll(self):
        return [dataclasses.replace(l, t_mono=l.t_mono + 10.0)
                if clean(l.text) == CONTROL_START else l for l in self._inner.poll()]


class DropMeasuredSpec(UartProxy):
    """Boot mode: drops the spec line of the measured (second) boot, so the
    span ends by `end` before a measured banner validated."""
    boots = 0

    def poll(self):
        out = []
        for l in self._inner.poll():
            text = clean(l.text)
            if text.startswith("boot,"):
                self.boots += 1
            if not (self.boots >= 2 and text.startswith("spec,")):
                out.append(l)
        return out


class LateMeasuredSpec(UartProxy):
    """Boot mode: the spec line of the measured (second) boot is stamped
    SHIFT_S late, i.e. just past t_on + BOOT_BANNER_S (0.5 s in the tests)."""
    SHIFT_S = 0.6
    boots = 0

    def poll(self):
        out = []
        for l in self._inner.poll():
            text = clean(l.text)
            if text.startswith("boot,"):
                self.boots += 1
            if self.boots >= 2 and text.startswith("spec,"):
                l = dataclasses.replace(l, t_mono=l.t_mono + self.SHIFT_S)
            out.append(l)
        return out


class StopBeforeEnd(MeterProxy):
    """No meter data from MARGIN samples before the firmware's end record on
    (the fake's ground truth): the end cut can never be mapped by a read."""
    MARGIN = 30_000                  # 0.3 s: < STALL_S while MEASURING
    stopped = False

    def poll(self):
        if self.stopped:
            return []
        blocks = self._inner.poll()
        end = self._inner.st.truth["end_sample"]
        if end is None:
            return blocks
        keep = [b for b in blocks if b.n_total <= end - self.MARGIN]
        self.stopped = len(keep) < len(blocks)
        return keep


class BudgetFlasher:
    """Records the budgets rig-run hands out; program() 'times out'."""

    def __init__(self, inner, seen):
        self.inner, self.seen = inner, seen

    def detect(self, budget_s, pump):
        self.seen.append(("detect", budget_s))
        return self.inner.detect(budget_s=budget_s, pump=pump)

    def program(self, elf, budget_s, pump):
        self.seen.append(("flash", budget_s))
        raise FlashTimeout("flash", 2, 3, budget_s)


class CancelInOpenocd:
    """Sets `cancel` as openocd starts `step`: the fake openocd's first pump()
    must raise Canceled from inside the call. `hit` records that it did."""

    def __init__(self, inner, cancel, step, hit):
        self.inner, self.cancel, self.step, self.hit = inner, cancel, step, hit

    def _call(self, step, fn):
        if step == self.step:
            self.cancel.set()
        try:
            return fn()
        except RUN.Canceled:
            self.hit.append(step)
            raise

    def detect(self, budget_s, pump):
        return self._call("detect", lambda: self.inner.detect(budget_s=budget_s, pump=pump))

    def program(self, elf, budget_s, pump):
        return self._call("flash", lambda: self.inner.program(elf, budget_s=budget_s, pump=pump))


def cancel_at_power_cycle(cancel, hit):
    """Meter wrapper: the 2nd power_off (the boot-mode power cycle; the 1st is
    the setup's) sets `cancel`, so it lands in the BOOT_OFF_S wait."""
    class CycleCancel(MeterProxy):
        n_off = 0

        def power_off(self):
            self._inner.power_off()
            self.n_off += 1
            if self.n_off == 2:
                hit.append("boot cycle")
                cancel.set()
    return CycleCancel


# -- both end paths ---------------------------------------------------------

@pytest.mark.parametrize("lag", ["0.12", "0.4"])
def test_end_path(job, tmp_path, monkeypatch, lag):
    monkeypatch.setenv("RIG_FAKE_LAG_S", lag)
    run(job)
    res = job / "results"
    m = meta(job)
    assert (m["end_reason"], m["job_status"], m["start_mode"]) == ("end", "ok", "uart")
    cur, bits, notes = open_trace(res)
    ref_cur, ref_bits = build_selftest_span()
    assert notes == []
    assert abs(len(cur) - len(ref_cur)) <= TOL                       # end cut
    assert abs(first_rise(bits, 0) - first_rise(ref_bits, 0)) <= TOL  # start cut
    assert m["duration_s"] == len(cur) / SAMPLE_RATE_HZ
    assert "start_cut_clamped_ms" not in m and "end_cut_clamped_ms" not in m
    assert abs(m["stream_gap_ms"]) < 5
    rows = read_channels_csv(res / "channels.csv")
    assert [r["signal"] for r in rows] == [signal_name(n) for n in range(N_SIGNALS)] + ["total"]
    assert all(r["schema"] == SCHEMA for r in rows)
    assert all(r["n_high"] == FRAMES and r["driven"] == "yes" for r in rows[:N_SIGNALS])
    assert m["energy_uJ"] == pytest.approx(rows[-1]["e_high_total_uJ"]) and m["i_mean_uA"] > 0
    assert m["rig_id"] == "rig-f" and m["backend"] == "fake" and m["job_id"] == "j1"
    assert m["max_duration_s"] == 10 and m["timeout_s"] == 5 and m["sample_rate_hz"] == 100000
    assert m["chip"] == "rp2350" and m["config"] == "c"
    assert set(m["setup_s"]) == {"settle", "detect", "flash", "wait_start"}
    assert isinstance(m["start_sample"], int) and m["measurement_start"] < m["measurement_end"]
    assert m["signals"]["signal 0"] == {"ppk2": "D0", "gpio": "GP2", "driven": True}
    assert [e["action"] for e in m["events"]] == ["start", "end"] and m["events_total"] == 2
    urows = uart_rows(job)
    order = [PHASES.index(r["phase"]) for r in urows]
    assert order == sorted(order)
    assert [(r["phase"], r["event"]) for r in urows if r["event"]] == [("pre", "start"),
                                                                       ("measure", "end")]
    assert (res / ".measuring").exists() and powered_off(tmp_path)


def test_max_duration_path_is_sample_exact(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "no-end")
    write_manifest(job, max_duration_s=0.5)
    run(job)
    m = meta(job)
    cur, _, _ = open_trace(job / "results")
    assert (m["end_reason"], m["job_status"]) == ("max_duration", "ok")
    assert len(cur) == 50_000 and m["duration_s"] == 0.5
    assert "ended_by_wall_clock" not in m and powered_off(tmp_path)


def test_wall_clock_backstop(job, monkeypatch):
    """MAX_OVERRUN_S < 0 fires the backstop at t_start + 0.4 s: the start cut
    is mapped by then (first read after the start arrives <= ~0.23 s later),
    but with 0.12 s lag at most ~28 000 of 50 000 samples are in. To rig-run
    this looks like a stream that lost samples."""
    monkeypatch.setattr(RUN, "MAX_OVERRUN_S", -0.1)
    write_manifest(job, max_duration_s=0.5)
    run(job)
    m = meta(job)
    assert m["end_reason"] == "max_duration" and m["ended_by_wall_clock"] is True
    assert 0 < m["duration_s"] < 0.5 and m["job_status"] == "ok"


def test_missing_start_fails_within_timeout(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "no-start")
    write_manifest(job, timeout_s=1)
    t = time.monotonic()
    with pytest.raises(RUN.RunError, match=r"no measurement start within timeout_s=1"):
        run(job)
    assert time.monotonic() - t < 1 + 1.5
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("error", "error") and "timeout_s=1" in m["error"]
    assert any(r["line"].startswith("boot,") for r in uart_rows(job))     # uart.csv kept
    assert not (job / "results" / ".measuring").exists() and powered_off(tmp_path)


def test_start_stamped_after_timeout_s_is_not_accepted(job, tmp_path):
    """§4.3: the start's stamp decides. Stamped after t0 + timeout_s, it fails
    the job at once with the no-start message."""
    write_manifest(job, timeout_s=1)
    t = time.monotonic()
    with pytest.raises(RUN.RunError, match=r"no measurement start within timeout_s=1"):
        run(job, Wrap(uart=LateStart))
    assert time.monotonic() - t < 1.0                   # at the line, not at the deadline
    assert [r["event"] for r in uart_rows(job)
            if r["line"] == CONTROL_START] == ["ignored:after timeout"]
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("error", "error")
    assert not (job / "results" / ".measuring").exists() and powered_off(tmp_path)


def test_meter_silent_in_drain_clamps_instead_of_stalling(job, tmp_path):
    """No samples from 0.3 s before the end line on. STALL_S would run out
    ~0.8 s after the end line, before CUT_WAIT_S; in DRAIN only CUT_WAIT_S
    bounds the pending end cut -> clamp, job ok (§5.1 step 6)."""
    run(job, Wrap(meter=StopBeforeEnd))
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("end", "ok")
    assert 250 < m["end_cut_clamped_ms"] < 450          # 0.3-0.4 s: block granularity 0.1 s
    assert any("end cut clamped" in w for w in m["warnings"])
    assert "error" not in m and powered_off(tmp_path)


# -- protocol noise -----------------------------------------------------------

@pytest.mark.parametrize("mode", ["stale-image", "partial-line"])
def test_noise_before_the_banner_is_harmless(job, monkeypatch, mode):
    monkeypatch.setenv("RIG_FAKE_MODE", mode)
    write_manifest(job, max_duration_s=0.5)
    run(job)
    m, rows = meta(job), uart_rows(job)
    assert (m["end_reason"], m["job_status"]) == ("max_duration", "ok")
    assert [r["event"] for r in rows
            if r["event"] and not r["event"].startswith("ignored:")] == ["start"]
    if mode == "stale-image":
        stale = [r for r in rows if r["phase"] == "preflash"]
        assert {r["event"] for r in stale if r["line"].startswith("!rig,")} == {"ignored:before flash"}
        assert any(r["line"].startswith("boot,") for r in stale)


@pytest.mark.parametrize("mode", ["early-start", "lookalike", "dup-start", "reboot"])
def test_protocol_noise_during_the_job(job, monkeypatch, mode):
    monkeypatch.setenv("RIG_FAKE_MODE", mode)
    run(job)
    m, rows = meta(job), uart_rows(job)
    assert (m["end_reason"], m["job_status"]) == ("end", "ok")
    assert [r["event"] for r in rows if r["event"] in ("start", "end")] == ["start", "end"]
    _, bits, _ = open_trace(job / "results")
    _, ref_bits = build_selftest_span()
    assert abs(first_rise(bits, 0) - first_rise(ref_bits, 0)) <= TOL
    if mode == "lookalike":
        assert any("!rig" in r["line"].lower() and r["event"] == "" for r in rows)
    if mode == "dup-start":
        assert [r["event"] for r in rows].count("ignored:duplicate start") >= 1
        assert any("duplicate start" in w for w in m["warnings"])
    if mode == "reboot":
        assert any(r["event"] == "reboot" and r["phase"] == "measure" for r in rows)
        assert m["reboots"] == 1


@pytest.mark.parametrize("mode,msg", [
    ("wrong-chip", "detected chip rp2040"),
    ("config-mismatch", "config"),
    ("bad-spec", "invalid banner"),
    ("old-spec", "older rig_marker"),
    ("end-first", "end before start"),
    ("meter-stall", "meter stalled"),
])
def test_failure_modes(job, tmp_path, monkeypatch, mode, msg):
    monkeypatch.setenv("RIG_FAKE_MODE", mode)
    with pytest.raises(RUN.RunError, match=msg):
        run(job)
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("error", "error") and m["error"]
    assert (job / "results" / "uart.csv").exists() and powered_off(tmp_path)


def test_hw_fail_keeps_a_readable_partial_trace(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "hw-fail")
    with pytest.raises(RuntimeError):
        run(job)
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("error", "error")
    cur, bits, notes = open_trace(job / "results")
    assert len(cur) > 0 and len(cur) == len(bits) and notes == []
    assert m["duration_s"] == len(cur) / SAMPLE_RATE_HZ and "start_sample" in m
    assert not (job / "results" / "channels.csv").exists() and powered_off(tmp_path)


def test_uart_failure_is_an_error(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "uart-fail")
    with pytest.raises(RuntimeError):
        run(job)
    assert meta(job)["job_status"] == "error" and powered_off(tmp_path)


def test_unhealthy_fails_before_the_meter_opens(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    with pytest.raises(RUN.RunError, match="unhealthy"):
        run(job)
    assert meta(job)["end_reason"] == "error" and not powered_off(tmp_path)


def test_quiet_driven_signal_is_not_an_error(job, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "quiet")
    write_manifest(job, max_duration_s=0.5)
    run(job)
    rows = read_channels_csv(job / "results" / "channels.csv")
    assert meta(job)["job_status"] == "ok"
    assert any(r["driven"] == "yes" and r["edges"] == 0 for r in rows[:N_SIGNALS])


# -- boot mode ----------------------------------------------------------------

def test_boot_mode_measures_the_cold_boot(job, tmp_path):
    write_manifest(job, start="boot")
    run(job)
    m, rows = meta(job), uart_rows(job)
    assert (m["start_mode"], m["end_reason"], m["job_status"]) == ("boot", "end", "ok")
    measured = [r for r in rows if r["phase"] == "measure"]
    assert measured[0]["line"].startswith("boot,")        # measured from power-on on
    assert any(r["event"] == "ignored:boot mode" for r in measured)
    assert any(r["phase"] == "pre" and r["line"].startswith("spec,") for r in rows)  # pre-check
    assert "reboots" not in m and powered_off(tmp_path)


def test_boot_mode_no_file_io_between_t_on_and_power_on(job, monkeypatch):
    """§5.2: t_on is taken right before the measured power_on(): the trace
    writer exists before the stamp, nothing creates files in between."""
    seq = []

    class Writer(TraceWriter):
        def __init__(self, res_dir):
            seq.append("writer")
            super().__init__(res_dir)

    begin_at = RUN.Session.begin_at

    def recording_begin_at(self, t_on):
        seq.append("begin_at")
        return begin_at(self, t_on)

    class PowerOn(MeterProxy):
        def power_on(self):
            seq.append("power_on")
            self._inner.power_on()

    monkeypatch.setattr(RUN, "TraceWriter", Writer)
    monkeypatch.setattr(RUN.Session, "begin_at", recording_begin_at)
    write_manifest(job, start="boot")
    run(job, Wrap(meter=PowerOn))
    assert seq == ["power_on", "writer", "begin_at", "power_on"]
    assert meta(job)["job_status"] == "ok"


def test_boot_mode_silent_image_fails_in_the_pre_check(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "boot-silent")
    write_manifest(job, timeout_s=1, start="boot")
    with pytest.raises(RUN.RunError,
                       match="no valid banner from the flashed image within timeout_s=1"):
        run(job)
    assert not (job / "results" / ".measuring").exists() and powered_off(tmp_path)


def test_boot_mode_banner_bound_after_power_on(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "boot-silent-after-cycle")
    monkeypatch.setattr(RUN, "BOOT_BANNER_S", 0.5)
    write_manifest(job, start="boot")
    with pytest.raises(RUN.RunError, match=r"BOOT_BANNER_S=0.5 s after power-on"):
        run(job)
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("error", "error")
    cur, _, notes = open_trace(job / "results")
    assert len(cur) > 0 and notes == [] and powered_off(tmp_path)


def test_boot_mode_banner_bound_holds_after_a_short_span(job, tmp_path, monkeypatch):
    """§5.2: the span (5 000 samples) ends long before BOOT_BANNER_S; rig-run
    keeps reading UART until t_on + BOOT_BANNER_S, then fails the job. The
    span's end_reason stays, job_status is error."""
    monkeypatch.setenv("RIG_FAKE_MODE", "boot-silent-after-cycle")
    monkeypatch.setattr(RUN, "BOOT_BANNER_S", 0.5)
    write_manifest(job, max_duration_s=0.05, start="boot")
    t = time.monotonic()
    with pytest.raises(RUN.RunError, match=r"boot mode: no valid banner within "
                                           r"BOOT_BANNER_S=0.5 s after power-on"):
        run(job)
    assert time.monotonic() - t > 0.5                   # waited past the span for the banner
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("max_duration", "error")
    assert "BOOT_BANNER_S" in m["error"]
    cur, _, notes = open_trace(job / "results")
    assert len(cur) == 5_000 and notes == [] and powered_off(tmp_path)


@pytest.mark.parametrize("max_duration_s,end_reason", [(10, "error"), (0.05, "max_duration")])
def test_boot_mode_measured_spec_stamped_past_the_bound_fails(job, tmp_path, monkeypatch,
                                                             max_duration_s, end_reason):
    """§5.2: a measured spec stamped just past t_on + BOOT_BANNER_S is not a
    valid banner, (a) while measuring (the long span is still running, the bound check
    in _measuring fires) and (b) in the tail after a short span."""
    monkeypatch.setattr(RUN, "BOOT_BANNER_S", 0.5)
    write_manifest(job, max_duration_s=max_duration_s, start="boot")
    with pytest.raises(RUN.RunError, match=r"BOOT_BANNER_S=0.5 s after power-on"):
        run(job, Wrap(uart=LateMeasuredSpec))
    m = meta(job)
    assert m["job_status"] == "error" and "BOOT_BANNER_S" in m["error"]
    assert m["end_reason"] == end_reason       # (a) aborted mid-span, (b) the span's own
    assert powered_off(tmp_path)


def test_boot_mode_early_end_without_banner_fails(job, tmp_path, monkeypatch):
    """`end` ends the span (~0.3 s, 3 frames) before any measured banner;
    the tail waits until t_on + BOOT_BANNER_S for it, then fails."""
    monkeypatch.setenv("RIG_FAKE_FRAMES", "3")
    monkeypatch.setattr(RUN, "BOOT_BANNER_S", 1.5)
    write_manifest(job, start="boot")
    with pytest.raises(RUN.RunError, match=r"BOOT_BANNER_S=1.5 s after power-on"):
        run(job, Wrap(uart=DropMeasuredSpec))
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("end", "error")
    rows = uart_rows(job)
    assert [r["event"] for r in rows if r["event"] == "end"] == ["end"]
    assert any(r["phase"] == "post" for r in rows)
    assert powered_off(tmp_path)


# -- cancel and signals -------------------------------------------------------

@pytest.mark.parametrize("state", ["settle", "detect", "flash", "wait_start", "boot cycle"])
def test_cancel_before_measuring(job, tmp_path, monkeypatch, state):
    """A cancel in every pre-measurement state ends the job within a poll:
    during openocd the pump raises inside detect/program (the real flasher
    then kills openocd, see test_flash), during the boot-mode power cycle it
    cuts the BOOT_OFF_S wait short."""
    cancel = threading.Event()
    hit = []
    backend = None
    if state == "settle":
        monkeypatch.setattr(RUN, "SETTLE_S", 3.0)
        threading.Timer(0.3, cancel.set).start()
    elif state == "wait_start":
        monkeypatch.setenv("RIG_FAKE_MODE", "no-start")
        threading.Timer(0.3, cancel.set).start()          # detect + flash take 0.1 s
    elif state in ("detect", "flash"):
        backend = Wrap(flasher=lambda f: CancelInOpenocd(f, cancel, state, hit))
    else:
        write_manifest(job, start="boot")
        monkeypatch.setattr(RUN, "BOOT_OFF_S", 3.0)
        backend = Wrap(meter=cancel_at_power_cycle(cancel, hit))
    t = time.monotonic()
    with pytest.raises(RUN.Canceled):
        run(job, backend, cancel)
    assert time.monotonic() - t < 1.5
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("canceled", "canceled")
    assert ("wait_start" if state == "boot cycle" else state) in m["setup_s"]
    assert not (job / "results" / ".measuring").exists() and powered_off(tmp_path)
    if state in ("detect", "flash", "boot cycle"):
        assert hit == [state]


def test_cancel_while_measuring(job, tmp_path):
    cancel = threading.Event()
    seen = {}

    def grab_and_cancel():
        seen["meta"] = meta(job)
        seen["marker"] = tomllib.loads((job / "results" / ".measuring").read_text())
        cancel.set()

    th = when_measuring(job, grab_and_cancel)
    with pytest.raises(RUN.Canceled):
        run(job, cancel=cancel)
    th.join(1)
    assert seen["meta"]["end_reason"] == "incomplete" and "job_status" not in seen["meta"]
    assert seen["marker"]["t_mono"] > 0 and seen["marker"]["max_duration_s"] == 10
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("canceled", "canceled")
    cur, _, notes = open_trace(job / "results")
    assert notes == [] and m.get("duration_s", 0) == len(cur) / SAMPLE_RATE_HZ
    assert powered_off(tmp_path)


def test_sigterm_while_measuring_exits_130_and_ignores_a_second_one(job, tmp_path, reg,
                                                                    monkeypatch):
    seen = []
    orig = RUN.results.write_meta

    def spy(path, data):
        if path.name == "meta.toml" and data.get("end_reason") != "incomplete":
            seen.append(signal.getsignal(signal.SIGTERM))
            os.kill(os.getpid(), signal.SIGTERM)          # second SIGTERM during cleanup
        orig(path, data)

    monkeypatch.setattr(RUN.results, "write_meta", spy)
    before = signal.getsignal(signal.SIGTERM)
    when_measuring(job, lambda: os.kill(os.getpid(), signal.SIGTERM))
    assert RUN.main(["--rig", "rig-f", "--registry", str(reg), str(job)]) == 130
    assert seen == [signal.SIG_IGN]
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("canceled", "canceled")
    assert signal.getsignal(signal.SIGTERM) == before and powered_off(tmp_path)


def test_sigint_while_waiting_for_start_exits_130(job, tmp_path, reg, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "no-start")
    before = signal.getsignal(signal.SIGINT)
    threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGINT)).start()
    assert RUN.main(["--rig", "rig-f", "--registry", str(reg), str(job)]) == 130
    assert meta(job)["end_reason"] == "canceled"
    assert signal.getsignal(signal.SIGINT) == before and powered_off(tmp_path)


# -- cleanup ------------------------------------------------------------------

def test_cleanup_order_and_cleanup_errors(job, tmp_path, monkeypatch):
    calls = []

    class RecWriter(TraceWriter):
        def close(self):
            calls.append("trace")
            super().close()
            raise OSError("disk gone")

    class RecCsv(UartCsv):
        def close(self):
            calls.append("uart.csv")
            super().close()

    class ExitRecorder(MeterProxy):
        def __exit__(self, *exc):
            calls.append("devices")
            return super().__exit__(*exc)

    orig = RUN.results.write_meta

    def spy(path, data):
        calls.append(path.name)
        orig(path, data)

    monkeypatch.setattr(RUN, "TraceWriter", RecWriter)
    monkeypatch.setattr(RUN, "UartCsv", RecCsv)
    monkeypatch.setattr(RUN.results, "write_meta", spy)
    write_manifest(job, max_duration_s=0.3)
    with pytest.raises(OSError, match="disk gone"):
        run(job, Wrap(meter=ExitRecorder))
    assert calls[-4:] == ["devices", "trace", "uart.csv", "meta.toml"]
    assert calls.index("meta.toml") < calls.index(".measuring")   # provisional meta first
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("max_duration", "error")
    assert m["error"] == "disk gone" and m["cleanup_errors"] == ["trace: disk gone"]
    assert not (job / "results" / "channels.csv").exists() and powered_off(tmp_path)


@pytest.mark.parametrize("mode", ["ok", "hw-fail"])
def test_output_off_before_the_uart_reader_is_joined(job, tmp_path, monkeypatch, mode):
    """§5.3 step 1: the DUT is switched off before any slow work; joining the
    UART reader may take up to its join timeout, so it comes after."""
    calls = []

    class OffRecorder(MeterProxy):
        def __exit__(self, *exc):
            calls.append("meter exit")
            return super().__exit__(*exc)

    class StopRecorder(UartProxy):
        def stop(self):
            calls.append(("uart stop", powered_off(tmp_path)))
            return self._inner.stop()

        def __exit__(self, *exc):
            calls.append("uart exit")
            return super().__exit__(*exc)

    monkeypatch.setenv("RIG_FAKE_MODE", mode)
    write_manifest(job, max_duration_s=0.3)
    if mode == "ok":
        run(job, Wrap(meter=OffRecorder, uart=StopRecorder))
    else:
        with pytest.raises(RuntimeError):
            run(job, Wrap(meter=OffRecorder, uart=StopRecorder))
    assert calls[:3] == ["meter exit", ("uart stop", True), "uart exit"]
    assert powered_off(tmp_path)


def test_first_error_wins_over_cleanup_errors(job, monkeypatch):
    class BadClose(TraceWriter):
        def close(self):
            super().close()
            raise OSError("disk gone")

    monkeypatch.setattr(RUN, "TraceWriter", BadClose)
    monkeypatch.setenv("RIG_FAKE_MODE", "hw-fail")
    with pytest.raises(RuntimeError) as exc:
        run(job)
    assert "disk gone" not in str(exc.value)
    m = meta(job)
    assert m["cleanup_errors"] == ["trace: disk gone"] and m["error"] == str(exc.value)


def test_enospc_while_measuring_keeps_what_was_written(job, monkeypatch):
    class FullDisk(TraceWriter):
        def append(self, cur, bits):
            if self.n >= 20_000:
                raise OSError(errno.ENOSPC, "No space left on device")
            super().append(cur, bits)

    monkeypatch.setattr(RUN, "TraceWriter", FullDisk)
    with pytest.raises(OSError) as exc:
        run(job)
    assert exc.value.errno == errno.ENOSPC
    cur, _, notes = open_trace(job / "results")
    assert meta(job)["end_reason"] == "error" and len(cur) >= 20_000 and notes == []


def test_meter_is_polled_without_gaps(job, monkeypatch):
    stamps = []

    class PollRecorder(MeterProxy):
        def poll(self):
            stamps.append(time.monotonic())
            return self._inner.poll()

    monkeypatch.setattr(RUN, "SETTLE_S", 0.3)
    write_manifest(job, max_duration_s=0.3)
    run(job, Wrap(meter=PollRecorder))
    assert len(stamps) > 20 and float(np.diff(stamps).max()) < RUN.MAX_POLL_GAP_S


# -- preflight and openocd budgets ------------------------------------------

def test_disk_space_preflight(job, tmp_path, monkeypatch):
    monkeypatch.setattr(RUN.shutil, "disk_usage",
                        lambda path: types.SimpleNamespace(total=10**12, used=0, free=10**6))
    with pytest.raises(RUN.RunError, match=r"free disk space.*1 MB free, \d+ MB needed"):
        run(job)
    assert meta(job)["end_reason"] == "error" and not powered_off(tmp_path)


@pytest.mark.parametrize("delta,ok", [(1, True), (-1, False)])
def test_disk_space_formula(job, monkeypatch, delta, ok):
    write_manifest(job, max_duration_s=0.3)
    need = 0.3 * 100_000 * 5 * 1.1 + 100_000_000
    monkeypatch.setattr(RUN.shutil, "disk_usage",
                        lambda path: types.SimpleNamespace(free=int(need) + delta))
    if ok:
        run(job)
    else:
        with pytest.raises(RUN.RunError, match="free disk space"):
            run(job)


def test_openocd_budget_is_what_timeout_s_has_left(job):
    seen = []
    write_manifest(job, timeout_s=2)
    with pytest.raises(RUN.RunError, match=r"timeout_s=2 exhausted during flash, attempt 2/3"):
        run(job, Wrap(flasher=lambda f: BudgetFlasher(f, seen)))
    (_, b_detect), (_, b_flash) = seen
    assert 1.0 < b_detect <= 2 and b_flash <= b_detect


def test_fake_openocd_out_of_timeout_s_names_the_step(job, monkeypatch):
    """The fake flasher itself runs out of budget (flash takes 1.0 s without
    RIG_RUN_FAST, timeout_s=1 leaves less): FlashTimeout -> RunError."""
    monkeypatch.delenv("RIG_RUN_FAST")
    write_manifest(job, timeout_s=1)
    with pytest.raises(RUN.RunError, match=r"timeout_s=1 exhausted during flash, attempt 1/1"):
        run(job)
    assert meta(job)["job_status"] == "error"


def test_openocd_budget_is_capped_by_openocd_max_s(job, monkeypatch):
    monkeypatch.setattr(RUN, "OPENOCD_MAX_S", 0.5)
    seen = []
    with pytest.raises(FlashTimeout):          # openocd's own limit: the flasher's message stands
        run(job, Wrap(flasher=lambda f: BudgetFlasher(f, seen)))
    assert [b for _, b in seen] == [0.5, 0.5]
    assert meta(job)["job_status"] == "error"


def test_settle_past_timeout_s_fails_naming_the_step(job, monkeypatch):
    monkeypatch.setattr(RUN, "SETTLE_S", 1.2)
    write_manifest(job, timeout_s=1)
    with pytest.raises(RUN.RunError, match="timeout_s=1 exhausted during settle"):
        run(job)


def test_manifest_pinned_to_other_rig(job, tmp_path):
    text = (job / "manifest.toml").read_text()
    (job / "manifest.toml").write_text(text.replace('dut = "rp2350"', 'dut = "rp2350"\nrig_id = "rig-x"'))
    with pytest.raises(RUN.RunError, match="rig-x"):
        run(job)
    assert meta(job)["end_reason"] == "error" and not powered_off(tmp_path)


def test_results_symlink_is_refused(job, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (job / "results").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(RUN.RunError, match="symlink"):
        run(job)
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_corrupt_job_toml_still_runs(job):
    """job.toml is submitter-written; a broken one costs the job_id, not the run."""
    (job / "job.toml").write_text("job_id = [unclosed\n")
    write_manifest(job, max_duration_s=0.3)
    run(job)
    assert "job_id" not in meta(job)


# -- main ---------------------------------------------------------------------

def test_main_cli_ok(job, reg):
    write_manifest(job, max_duration_s=0.3)
    assert RUN.main(["--rig", "rig-f", "--registry", str(reg), str(job)]) == 0
    assert "measurement end: max_duration" in (job / "results" / "run.log").read_text()


def test_main_cli_env_and_failure(job, reg, monkeypatch):
    monkeypatch.setenv("RIG_ID", "rig-f")
    monkeypatch.setenv("RIG_REGISTRY", str(reg))
    monkeypatch.setenv("RIG_FAKE_MODE", "wrong-chip")
    assert RUN.main([str(job)]) == 1
    assert "rp2040" in (job / "results" / "run.log").read_text()


@pytest.mark.parametrize("exc,rc", [
    (RuntimeError("UART reader failed: unplugged"), 1),
    (OSError(errno.ENOSPC, "No space left on device"), 1),
    (DeviceNotFound("no probe with serial P"), 3),     # a RuntimeError: its clause stays first
    (RUN.Canceled("canceled by SIGTERM/SIGINT or cancel request"), 130),
])
def test_main_exit_codes(job, reg, monkeypatch, exc, rc):
    def boom(*a, **kw):
        raise exc

    monkeypatch.setattr(RUN, "run_job", boom)
    assert RUN.main(["--rig", "rig-f", "--registry", str(reg), str(job)]) == rc
    assert str(exc) in (job / "results" / "run.log").read_text()


def test_main_unknown_rig(job, reg):
    assert RUN.main(["--rig", "nope", "--registry", str(reg), str(job)]) == 1


def test_file_logger_does_not_propagate(job):
    assert RUN._setup_log(job).propagate is False


# -- review focus: very short span, wall-clock jump ---------------------------

def test_tiny_max_duration_succeeds(job, monkeypatch):
    """max_duration_s = 0.001: 100 samples, still a valid job and channels.csv."""
    monkeypatch.setenv("RIG_FAKE_MODE", "no-end")
    write_manifest(job, max_duration_s=0.001)
    run(job)
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("max_duration", "ok")
    assert m["duration_s"] == pytest.approx(0.001, abs=1e-9)
    cur, _, _ = open_trace(job / "results")
    assert len(cur) == 100
    rows = read_channels_csv(job / "results" / "channels.csv")
    assert [r["signal"] for r in rows] == [f"signal {n}" for n in range(8)] + ["total"]
    # the first rise is 50 ms in: no complete high interval, so empty medians
    assert all(r["t_high_us"] == "" and r["e_high_uJ"] == "" for r in rows[:N_SIGNALS])


@pytest.mark.parametrize("jump_s", [3600.0, -3600.0])
def test_wall_clock_jump_does_not_move_limits(job, monkeypatch, jump_s):
    """An NTP step of the wall clock (time.time) while measuring moves neither
    max_duration_s nor the cuts nor the backstop: they run on
    time.monotonic() only; wall time feeds display fields only."""
    real, step = time.time, [0.0]
    monkeypatch.setattr(time, "time", lambda: real() + step[0])
    monkeypatch.setenv("RIG_FAKE_MODE", "no-end")
    write_manifest(job, max_duration_s=0.5)
    th = when_measuring(job, lambda: step.__setitem__(0, jump_s))
    run(job)
    th.join(1)
    assert step[0] == jump_s                                       # the jump happened mid-job
    m = meta(job)
    assert (m["end_reason"], m["job_status"]) == ("max_duration", "ok")
    assert m["duration_s"] == pytest.approx(0.5, abs=1e-5)
    assert "ended_by_wall_clock" not in m
