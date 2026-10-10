import threading

import numpy as np
import pytest

import rig.synth as S
from rig import fake as F
from rig.backends import FlashError, MeterError, get_backend
from rig.flash import FlashTimeout
from rig.registry import RigEntry
from rig.signals import DT_S, energy_uJ
from rig.sync import OffsetEstimator, tx_time_s
from rig.uart import control_event

ENTRY = RigEntry("rig-f", "rp2350", "P", "K", 1, {}, backend="fake")
BUDGET = 60.0


class ManualClock:
    """Fake time: sleep() advances it, nothing blocks."""

    def __init__(self, t: float = 1000.0):
        self.t = t

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += max(s, 0.0)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    monkeypatch.setenv("RIG_FAKE_OFF_LOG", str(tmp_path / "off.log"))
    for k in ("RIG_RUN_FAST", "RIG_FAKE_LAG_S", "RIG_FAKE_FRAMES", "RIG_FAKE_HANG_AT"):
        monkeypatch.delenv(k, raising=False)
    yield tmp_path / "off.log"


@pytest.fixture
def elf(tmp_path):
    (tmp_path / "manifest.toml").write_text('[firmware]\nconfig_id = "cfg1"\n')
    p = tmp_path / "firmware.elf"
    p.write_bytes(b"\x7fELF")
    return p


class Rig:
    """Drives the fake like rig-run's uart mode (spec §5.1), on a ManualClock."""

    def __init__(self, elf, frames: int = 3):
        self.clock = ManualClock()
        self.be = F.FakeBackend(clock=self.clock)
        self.st = self.be._st(ENTRY)
        self.st.frames = frames                     # short span keeps the tests fast
        self.m, self.u = self.be.meter(ENTRY), self.be.uart(ENTRY)
        self.fl = self.be.flasher(ENTRY)
        self.elf = elf
        self.blocks, self.batches, self.polls = [], [], 0

    @property
    def lines(self):
        return [ln for b in self.batches for ln in b]

    def pump(self):
        self.polls += 1
        self.blocks += self.m.poll()
        got = self.u.poll()
        if got:
            self.batches.append(got)

    def wait(self, s: float):
        end = self.clock.now() + s
        while self.clock.now() < end:
            self.pump()
            self.clock.sleep(F.PUMP_S)
        self.pump()

    def setup(self, program: bool = True):
        self.m.power_off()
        self.u.drain()
        self.u.start()
        self.m.start()
        self.m.power_on()
        self.wait(0.05)
        assert self.fl.detect(BUDGET, self.pump) == "rp2350"
        self.t_flash = self.clock.now()
        if program:
            self.fl.program(self.elf, BUDGET, self.pump)
        return self

    def samples(self):
        cur = np.concatenate([b.current_uA for b in self.blocks])
        bits = np.concatenate([b.bits for b in self.blocks])
        return cur, bits

    def mapped(self, text: str, nth: int = 0) -> int:
        """Sample the host maps the nth exact `text` line to (spec §6)."""
        est = OffsetEstimator()
        for b in self.blocks:
            est.add(b.t_read, b.n_total)
        ln = [ln for ln in self.lines if ln.text == text][nth]
        assert est.ready(ln.t_mono)
        return est.sample_at(ln.t_mono, tx_time_s(ln.text))


def fresh(r: Rig):
    return [ln.text for ln in r.lines if ln.t_mono >= r.t_flash]


# -- synth ---------------------------------------------------------------------

def test_synth_has_no_training_names():
    for old in ("PHASE_US", "MARKERS", "Levels", "build_period", "expected_phase_uJ", "NAMES"):
        assert not hasattr(S, old)


def test_selftest_span_layout():
    cur, bits = S.build_selftest_span()
    assert cur.dtype == np.float32 and bits.dtype == np.uint8
    assert S.FRAMES == 20 and S.FRAME_MS == 100 and S.SYNC_GAP_MS == 50
    assert len(cur) == len(bits) == S.span_samples() == (50 + 19 * 100 + 8 + 50) * 100
    rises = list(S.frame_rises())
    assert rises[0] == 5000 and rises[-1] == 5000 + 19 * 10000
    for n in range(8):
        ch = (bits >> n) & 1
        r = np.flatnonzero(np.diff(ch.astype(np.int8)) > 0) + 1
        f = np.flatnonzero(np.diff(ch.astype(np.int8)) < 0) + 1
        assert list(r) == rises                                   # all eight rise together
        assert list(f - r) == [S.width_ms(n) * 100] * 20         # signal n: n+1 ms
    assert not bits[:5000].any() and not bits[rises[-1] + 800:].any()
    assert len(cur) - (rises[-1] + 800) == 5000                   # end 50 ms after last fall
    load = np.flatnonzero(cur == S.LOAD_UA)
    assert np.array_equal(load, np.flatnonzero((bits >> 7) & 1))  # load while signal 7 high
    assert set(np.unique(cur)) == {S.IDLE_UA, S.LOAD_UA}


def test_selftest_span_energies():
    cur, bits = S.build_selftest_span()
    r = 5000
    for n in range(8):
        e = energy_uJ(cur[r:r + S.width_ms(n) * 100])
        assert e == pytest.approx(S.expected_e_high_uJ(n), rel=1e-6)
    assert energy_uJ(cur) == pytest.approx(S.expected_span_uJ(), rel=1e-6)
    assert S.expected_e_high_uJ(7) == pytest.approx(3.3 * 26000 * 8e-3)
    with pytest.raises(ValueError):
        S.build_selftest_span(0)


# -- backend basics ----------------------------------------------------------------

def test_get_backend_selects_fake():
    assert isinstance(get_backend(ENTRY), F.FakeBackend)


def test_modes_cover_the_spec(monkeypatch):
    assert set(F.MODES) == {
        "ok", "no-start", "no-end", "early-start", "end-first", "dup-start", "lookalike",
        "stale-image", "partial-line", "reboot", "bad-spec", "old-spec", "boot-silent",
        "boot-silent-after-cycle", "hw-fail", "meter-stall", "uart-fail", "hang",
        "unhealthy", "wrong-chip", "config-mismatch", "quiet"}
    monkeypatch.setenv("RIG_FAKE_MODE", "no-d0")
    with pytest.raises(ValueError, match="RIG_FAKE_MODE"):
        F.FakeBackend()._st(ENTRY)


def test_bad_env_rejected(monkeypatch):
    monkeypatch.setenv("RIG_FAKE_HANG_AT", "later")
    with pytest.raises(ValueError, match="RIG_FAKE_HANG_AT"):
        F.FakeBackend()._st(ENTRY)


def test_run_fast_shortens_timeline_not_clock(monkeypatch):
    st = F.FakeBackend()._st(ENTRY)
    assert (st.frames, st.detect_s, st.flash_s) == (S.FRAMES, F.DETECT_S, F.FLASH_S)
    monkeypatch.setenv("RIG_RUN_FAST", "1")
    st = F.FakeBackend()._st(ENTRY)
    assert (st.frames, st.detect_s, st.flash_s) == (F.FAST_FRAMES, F.FAST_DETECT_S, F.FAST_FLASH_S)
    assert isinstance(st.clock, F._Clock)
    monkeypatch.setenv("RIG_FAKE_FRAMES", "20")      # selftest-shaped run under RIG_RUN_FAST
    assert F.FakeBackend()._st(ENTRY).frames == 20


def test_off_log_written(_env):
    be = F.FakeBackend(clock=ManualClock())
    with be.meter(ENTRY) as m:
        m.power_on()
    assert not be._st(ENTRY).powered
    be.force_off(ENTRY)
    assert _env.read_text().splitlines() == ["off rig-f", "off rig-f"]


def test_flasher_needs_power_and_elf(tmp_path, elf):
    be = F.FakeBackend(clock=ManualClock())
    fl = be.flasher(ENTRY)
    with pytest.raises(FlashError, match="powered"):
        fl.detect(BUDGET, lambda: None)
    be.meter(ENTRY).power_on()
    with pytest.raises(FlashError, match="not found"):
        fl.program(tmp_path / "missing.elf", BUDGET, lambda: None)


def test_flasher_pumps_and_honours_budget(elf):
    clock = ManualClock()
    be = F.FakeBackend(clock=clock)
    be.meter(ENTRY).power_on()
    calls = []
    t0 = clock.now()
    be.flasher(ENTRY).program(elf, BUDGET, lambda: calls.append(clock.now()))
    assert clock.now() - t0 == pytest.approx(F.FLASH_S)
    assert len(calls) >= F.FLASH_S / F.PUMP_S
    assert max(np.diff(calls)) <= F.PUMP_S + 1e-9                 # no gap in the pumping
    t0 = clock.now()
    with pytest.raises(FlashTimeout, match="budget") as exc:
        be.flasher(ENTRY).program(elf, 0.1, lambda: None)
    assert clock.now() - t0 == pytest.approx(0.1)
    assert isinstance(exc.value, FlashError)                      # callers catching FlashError still do
    assert (exc.value.step, exc.value.attempt, exc.value.attempts) == ("flash", 1, 1)
    assert exc.value.budget_s == 0.1
    with pytest.raises(FlashTimeout) as exc:
        be.flasher(ENTRY).detect(0.1, lambda: None)               # DETECT_S = 0.3 > 0.1
    assert exc.value.step == "detect"


def test_pump_exception_propagates(elf):
    be = F.FakeBackend(clock=ManualClock())
    be.meter(ENTRY).power_on()

    def pump():
        raise RuntimeError("cancel")
    with pytest.raises(RuntimeError, match="cancel"):
        be.flasher(ENTRY).detect(BUDGET, pump)


# -- ok: lines, blocks, truth ------------------------------------------------------

def test_ok_lines_in_order_and_fresh(elf):
    r = Rig(elf).setup()
    r.wait(0.6)
    assert fresh(r) == ["boot,rig_fake,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes",
                        "spec,config=cfg1,signals=0|1|2|3|4|5|6|7",
                        "fake app ready", "!rig,start", "!rig,end", "fake app done"]
    assert all(ln.t_mono >= r.t_flash for ln in r.lines)          # old image is silent
    stamps = [ln.t_mono for ln in r.lines]
    assert stamps == sorted(stamps)
    assert all(ln.t_wall == pytest.approx(r.st.wall(ln.t_mono)) for ln in r.lines)


def test_ok_truth_matches_lines_and_samples(elf):
    r = Rig(elf).setup()
    r.wait(0.8)
    t = r.st.truth
    assert t["start_sample"] is not None and t["end_sample"] - t["start_sample"] == S.span_samples(3)
    # the stamp is the arrival of the record's last byte
    start = next(ln for ln in r.lines if ln.text == "!rig,start")
    assert start.t_mono == pytest.approx(
        r.st.t_stream0 + t["start_sample"] * DT_S + tx_time_s("!rig,start"), abs=1e-9)
    # the host's mapping (spec §6) lands exactly on the truth
    assert r.mapped("!rig,start") == t["start_sample"]
    assert r.mapped("!rig,end") == t["end_sample"]
    cur, bits = r.samples()
    span_cur, span_bits = S.build_selftest_span(3)
    a, b = t["start_sample"], t["end_sample"]
    assert np.array_equal(bits[a:b], span_bits) and np.array_equal(cur[a:b], span_cur)
    assert not bits[:a].any() and not bits[b:].any()
    assert t["boot_samples"] == [t["events"][0][0]] and [e for _, e in t["events"]] == [
        "boot", "spec", "start", "end"]


def test_blocks_size_order_and_delivery_lag(elf):
    r = Rig(elf).setup()
    r.wait(0.6)
    assert {len(b.bits) for b in r.blocks} == {F.BLOCK}
    assert [b.n_total for b in r.blocks] == [F.BLOCK * (k + 1) for k in range(len(r.blocks))]
    t0 = r.st.t_stream0
    for k, b in enumerate(r.blocks):
        assert b.t_read == pytest.approx(t0 + b.n_total * DT_S + F.READ_LAT_S[k % 5])
    # at the moment the start line arrives its sample has not been delivered yet
    start = next(ln for ln in r.lines if ln.text == "!rig,start")
    seen = [b.n_total for b in r.blocks if b.t_read + r.st.lag <= start.t_mono]
    assert max(seen) <= r.st.truth["start_sample"]


def test_first_block_waits_for_lag(monkeypatch):
    monkeypatch.setenv("RIG_FAKE_LAG_S", "0.5")
    clock = ManualClock()
    m = F.FakeBackend(clock=clock).meter(ENTRY)
    m.start()
    clock.sleep(0.1 + 0.49)
    assert m.poll() == []
    clock.sleep(0.02)
    got = m.poll()
    assert [b.n_total for b in got] == [F.BLOCK]


def test_some_polls_are_empty_without_losing_samples():
    clock = ManualClock()
    m = F.FakeBackend(clock=clock).meter(ENTRY)
    m.start()
    clock.sleep(5.0)                     # 50 Blocks due
    got = [m.poll() for _ in range(F.EMPTY_POLL_EVERY)]
    assert got[-1] == [] and sum(len(g) for g in got) == len(got[0]) > 40
    clock.sleep(0.1)
    assert m.poll()[0].n_total == got[0][-1].n_total + F.BLOCK
    m.stop()
    clock.sleep(1.0)
    assert m.poll() == []


def test_samples_follow_power(elf):
    r = Rig(elf).setup(program=False)
    r.m.power_off()
    t_off = r.clock.now()
    r.wait(0.4)
    cur, _ = r.samples()
    on = r.st.truth["power_on_sample"]
    off = round((t_off - r.st.t_stream0) / DT_S)
    assert not cur[:on].any() and (cur[on:off] == S.IDLE_UA).all() and not cur[off:].any()


def test_collect_for_hand_tools():
    clock = ManualClock()
    be = F.FakeBackend(clock=clock)
    m = be.meter(ENTRY)
    m.power_on()
    cur, bits = m.collect(0.25)
    assert len(cur) == len(bits) == 25000 and (cur == S.IDLE_UA).all()


def test_uart_start_twice_raises_and_stop_returns_rest(elf):
    r = Rig(elf).setup()
    with pytest.raises(RuntimeError):
        r.u.start()
    r.clock.sleep(0.05)
    rest = r.u.stop()
    assert [ln.text for ln in rest][:2] == ["boot,rig_fake,chip=rp2350,sys_clk_khz=150000,"
                                            "dwt_cyccnt=yes", "spec,config=cfg1,signals=0|1|2|3|4|5|6|7"]
    assert r.u.poll() == []


def test_power_off_cuts_the_firmware(elf):
    r = Rig(elf).setup()
    r.wait(0.05)                         # banner out, start not yet
    r.m.power_off()
    r.wait(0.5)
    assert "!rig,start" not in fresh(r) and r.st.truth["start_sample"] is None
    assert not r.samples()[1].any()


# -- modes ---------------------------------------------------------------------

def _mode(monkeypatch, mode):
    monkeypatch.setenv("RIG_FAKE_MODE", mode)


def test_stale_image_lines_precede_t_flash(monkeypatch, elf):
    _mode(monkeypatch, "stale-image")
    r = Rig(elf).setup()
    r.wait(0.6)
    old = [ln.text for ln in r.lines if ln.t_mono < r.t_flash]
    assert old == ["boot,old_fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes",
                   "spec,config=old_cfg,signals=0", "!rig,start", "!rig,end"]
    assert fresh(r)[:2] == ["boot,rig_fake,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes",
                            "spec,config=cfg1,signals=0|1|2|3|4|5|6|7"]
    t = r.st.truth                       # truth is the new image only
    assert r.mapped("!rig,start", nth=1) == t["start_sample"]
    assert r.mapped("!rig,end", nth=1) == t["end_sample"]


def test_stale_image_cdc_bytes_dropped_by_drain(monkeypatch):
    _mode(monkeypatch, "stale-image")
    clock = ManualClock()
    be = F.FakeBackend(clock=clock)
    u = be.uart(ENTRY)
    u.start()                                    # no drain(): stale bytes come out
    assert [ln.text for ln in u.poll()] == ["!rig,end", "!rig,start", "boot,old_fw"]
    u2 = F.FakeBackend(clock=clock).uart(ENTRY)
    u2.drain()
    u2.start()
    assert u2.poll() == []


def test_partial_line_and_garbage_byte(monkeypatch, elf):
    _mode(monkeypatch, "partial-line")
    r = Rig(elf).setup()
    r.wait(0.6)
    texts = fresh(r)
    assert texts[0] == "\x00" and texts[1].startswith("boot,")
    i = texts.index("!rig,start")
    assert texts[i - 1] == "progress 1/3"        # terminated by the record's leading CRLF
    assert r.mapped("!rig,start") == r.st.truth["start_sample"]


def test_lookalike_only_exact_lines_are_control(monkeypatch, elf):
    _mode(monkeypatch, "lookalike")
    r = Rig(elf).setup()
    r.wait(0.6)
    texts = fresh(r)
    assert texts.count("x!rig,start") == 2 and "!RIG,START" in texts
    events = [control_event(t) for t in texts if control_event(t)]
    assert events == ["start", "end"]
    t = r.st.truth
    assert r.mapped("!rig,start") == t["start_sample"] and r.mapped("!rig,end") == t["end_sample"]


def test_early_start_same_read_as_spec(monkeypatch, elf):
    _mode(monkeypatch, "early-start")
    r = Rig(elf).setup()
    r.wait(0.6)
    batch = next(b for b in r.batches if any(ln.text.startswith("spec,") for ln in b))
    assert [ln.text for ln in batch][1:3] == ["spec,config=cfg1,signals=0|1|2|3|4|5|6|7",
                                             "!rig,start"]
    t = r.st.truth
    spec_at, start_at = t["events"][1][0], t["events"][2][0]
    assert start_at - spec_at == F._wire_samples(F._rec("spec,config=cfg1,signals=0|1|2|3|4|5|6|7"))
    assert r.mapped("!rig,start") == t["start_sample"]


def test_end_first(monkeypatch, elf):
    _mode(monkeypatch, "end-first")
    r = Rig(elf).setup()
    r.wait(0.8)
    ctl = [t for t in fresh(r) if control_event(t)]
    assert ctl == ["!rig,end", "!rig,start", "!rig,end"]
    tags = [e for _, e in r.st.truth["events"]]
    assert tags == ["boot", "spec", "end", "start", "end"]


def test_dup_start(monkeypatch, elf):
    _mode(monkeypatch, "dup-start")
    r = Rig(elf).setup()
    r.wait(0.6)
    assert [t for t in fresh(r) if control_event(t)] == ["!rig,start", "!rig,start", "!rig,end"]
    t = r.st.truth
    assert r.mapped("!rig,start") == t["start_sample"]
    assert r.mapped("!rig,start", nth=1) == t["start_sample"] + 2000
    assert t["end_sample"] - t["start_sample"] == S.span_samples(3)


def test_no_start(monkeypatch, elf):
    _mode(monkeypatch, "no-start")
    r = Rig(elf).setup()
    r.wait(1.0)
    assert fresh(r)[:3] == ["boot,rig_fake,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes",
                            "spec,config=cfg1,signals=0|1|2|3|4|5|6|7", "fake app ready"]
    assert not any(control_event(t) for t in fresh(r))
    assert r.st.truth["start_sample"] is None and not r.samples()[1].any()


def test_no_end(monkeypatch, elf):
    _mode(monkeypatch, "no-end")
    r = Rig(elf).setup()
    r.wait(1.0)
    assert [t for t in fresh(r) if control_event(t)] == ["!rig,start"]
    t = r.st.truth
    assert t["start_sample"] is not None and t["end_sample"] is None
    assert r.samples()[1][t["start_sample"]:].any()


def test_reboot_restarts_firmware(monkeypatch, elf):
    _mode(monkeypatch, "reboot")
    r = Rig(elf).setup()
    r.wait(1.0)
    texts = fresh(r)
    assert sum(t.startswith("boot,") for t in texts) == 2
    assert [t for t in texts if control_event(t)] == ["!rig,start", "!rig,start", "!rig,end"]
    t = r.st.truth
    boot2 = t["boot_samples"][1]
    assert t["start_sample"] < boot2 < t["end_sample"]
    # second run: new origin, same timeline from its boot on
    starts = [s for s, e in t["events"] if e == "start"]
    assert starts[1] - boot2 == starts[0] - t["boot_samples"][0]
    _, bits = r.samples()
    s0 = starts[0]
    assert bits[s0 + 15000] == 0xFF                       # frame 1 rose
    assert bits[boot2 - 1] == 0 and not bits[boot2:starts[1]].any()   # reset mid-frame
    assert r.mapped("!rig,end") == t["end_sample"]


def test_bad_spec_and_old_spec(monkeypatch, elf):
    _mode(monkeypatch, "bad-spec")
    r = Rig(elf).setup()
    r.wait(0.2)
    assert fresh(r)[1] == "err,signals,range"
    _mode(monkeypatch, "old-spec")
    r = Rig(elf).setup()
    r.wait(0.2)
    spec = fresh(r)[1]
    assert spec == "spec,config=cfg1,chan=D0:a|D1:b" and "signals=" not in spec


def test_config_mismatch_and_wrong_chip(monkeypatch, elf):
    _mode(monkeypatch, "config-mismatch")
    r = Rig(elf).setup()
    r.wait(0.1)
    assert fresh(r)[1] == "spec,config=stale_cfg1,signals=0|1|2|3|4|5|6|7"
    _mode(monkeypatch, "wrong-chip")
    be = F.FakeBackend(clock=ManualClock())
    be.meter(ENTRY).power_on()
    assert be.flasher(ENTRY).detect(BUDGET, lambda: None) == "rp2040"


def test_unhealthy_is_read_live(monkeypatch):
    be = F.FakeBackend()
    assert be.health(ENTRY) is None
    _mode(monkeypatch, "unhealthy")
    assert "unhealthy" in be.health(ENTRY)


def test_quiet_signal_never_toggles(monkeypatch, elf):
    _mode(monkeypatch, "quiet")
    r = Rig(elf).setup()
    r.wait(0.8)
    t = r.st.truth
    _, bits = r.samples()
    span = bits[t["start_sample"]:t["end_sample"]]
    assert not ((span >> F.QUIET_SIGNAL) & 1).any()
    assert all(((span >> n) & 1).any() for n in range(8) if n != F.QUIET_SIGNAL)
    assert "signals=0|1|2|3|4|5|6|7" in fresh(r)[1]           # still declared as driven


def test_boot_silent(monkeypatch, elf):
    _mode(monkeypatch, "boot-silent")
    r = Rig(elf).setup()
    r.wait(1.0)
    assert r.lines == [] and not r.samples()[1].any()


def test_power_cycle_restarts_firmware(elf):
    """Boot mode: off -> on boots the new image again, new origin (spec §5.2)."""
    r = Rig(elf).setup()
    r.wait(0.05)
    r.m.power_off()
    r.wait(0.2)
    t_on = r.clock.now()
    r.m.power_on()
    r.wait(0.8)
    t = r.st.truth
    assert t["power_on_sample"] == round((t_on - r.st.t_stream0) / DT_S)
    assert t["boot_samples"] == [t["power_on_sample"] + F.BANNER_AT]
    assert t["start_sample"] - t["power_on_sample"] == F.BANNER_AT + S.BOOT_DELAY_MS * 100
    after = [ln.text for ln in r.lines if ln.t_mono >= t_on]
    assert after[:2] == ["boot,rig_fake,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes",
                         "spec,config=cfg1,signals=0|1|2|3|4|5|6|7"]
    assert r.mapped("!rig,start") == t["start_sample"]      # the first run never sent one


def test_boot_silent_after_cycle(monkeypatch, elf):
    _mode(monkeypatch, "boot-silent-after-cycle")
    r = Rig(elf).setup()
    r.wait(0.05)
    assert fresh(r)[0].startswith("boot,")               # post-flash run talks
    r.m.power_off()
    t_on = r.clock.now()
    r.m.power_on()
    r.wait(0.8)
    assert [ln for ln in r.lines if ln.t_mono >= t_on] == []
    assert r.st.truth["start_sample"] is None


def test_meter_stall(monkeypatch, elf):
    _mode(monkeypatch, "meter-stall")
    r = Rig(elf).setup()
    r.wait(0.2)
    t_start = next(ln for ln in r.lines if ln.text == "!rig,start").t_mono
    r.wait(t_start + F.TROUBLE_AFTER_S - r.clock.now())
    n = len(r.blocks)
    r.wait(2.0)
    assert len(r.blocks) == n and n > 0


def test_hw_fail_raises_meter_error(monkeypatch, elf):
    _mode(monkeypatch, "hw-fail")
    r = Rig(elf).setup()
    r.wait(0.2)
    assert any(ln.text == "!rig,start" for ln in r.lines)
    with pytest.raises(MeterError, match="hw-fail"):
        r.wait(1.0)


def test_uart_fail_raises(monkeypatch, elf):
    _mode(monkeypatch, "uart-fail")
    r = Rig(elf).setup()
    r.wait(0.2)
    assert any(ln.text == "!rig,start" for ln in r.lines)
    with pytest.raises(RuntimeError, match="UART reader failed") as exc:
        r.wait(1.0)
    assert not isinstance(exc.value, MeterError)         # a UART fault, not a meter fault


def _blocked(fn, *args):
    """Run fn in a thread; returns (thread, errors raised by fn)."""
    errs = []

    def target():
        try:
            fn(*args)
        except MeterError as e:
            errs.append(e)
    th = threading.Thread(target=target, daemon=True)
    th.start()
    return th, errs


def test_hang_while_measuring_blocks_poll(monkeypatch, elf):
    _mode(monkeypatch, "hang")
    r = Rig(elf).setup()
    r.wait(0.2)
    assert any(ln.text == "!rig,start" for ln in r.lines)
    r.clock.sleep(1.0)
    th, errs = _blocked(r.m.poll)
    th.join(0.2)
    assert th.is_alive()                 # wedged: neither pump nor cancel get a turn
    r.st.unhang.set()
    th.join(2.0)
    assert not th.is_alive() and len(errs) == 1


def test_hang_at_setup_blocks_program(monkeypatch, elf):
    _mode(monkeypatch, "hang")
    monkeypatch.setenv("RIG_FAKE_HANG_AT", "setup")
    r = Rig(elf).setup(program=False)
    th, errs = _blocked(r.fl.program, r.elf, BUDGET, r.pump)
    th.join(0.2)
    assert th.is_alive()
    r.st.unhang.set()
    th.join(2.0)
    assert not th.is_alive() and len(errs) == 1


def test_trouble_is_relative_to_the_measured_start_in_boot_mode(elf):
    """Spec §5.2: program -> pre-check -> power_off -> 0.2 s -> power_on."""
    r = Rig(elf).setup()
    r.wait(0.15)
    r.m.power_off()
    r.wait(0.2)
    r.m.power_on()
    r.wait(0.8)
    t_start = r.st.t_stream0 + r.st.truth["start_sample"] * DT_S
    assert r.st.trouble_at - t_start == pytest.approx(F.TROUBLE_AFTER_S)


def test_cut_before_start_leaves_no_stale_trouble(elf):
    r = Rig(elf).setup()
    assert r.st.trouble_at is not None           # armed by the post-flash run
    r.m.power_off()                               # ... cut before that run reached its start
    assert r.st.trouble_at is None


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "-1", "fast"])
def test_bad_lag_rejected(monkeypatch, value):
    monkeypatch.setenv("RIG_FAKE_LAG_S", value)
    with pytest.raises(ValueError, match="RIG_FAKE_LAG_S"):
        F.FakeBackend()._st(ENTRY)


@pytest.mark.parametrize("value", ["abc", "1.5", "0"])
def test_bad_frames_rejected(monkeypatch, value):
    monkeypatch.setenv("RIG_FAKE_FRAMES", value)
    with pytest.raises(ValueError, match="RIG_FAKE_FRAMES"):
        F.FakeBackend()._st(ENTRY)
