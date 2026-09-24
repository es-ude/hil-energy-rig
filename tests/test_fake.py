import numpy as np
import pytest

from rig.profiles.train_steps.records import TrainSpec, parse_wins, phase_cycles
from rig.profiles.train_steps import analysis as A
from rig.backends import FlashError, get_backend
from rig.fake import FakeBackend
from rig.registry import RigEntry
from rig.synth import MARKERS, expected_phase_uJ
from rig.uart import parse_banner

ENTRY = RigEntry("rig-f", "rp2350", "P", "K", 1, {}, backend="fake")


@pytest.fixture(autouse=True)
def _mode(monkeypatch, tmp_path):
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    monkeypatch.setenv("RIG_FAKE_OFF_LOG", str(tmp_path / "off.log"))
    yield tmp_path / "off.log"


def test_get_backend_selects_fake():
    assert isinstance(get_backend(ENTRY), FakeBackend)


def test_fake_full_cycle_is_deterministic(tmp_path):
    be = FakeBackend()
    assert be.health(ENTRY) is None
    with be.meter(ENTRY) as m, be.uart(ENTRY) as u:
        m.power_on()
        u.drain()
        fl = be.flasher(ENTRY)
        assert fl.detect() == "rp2350"
        elf = tmp_path / "fw.elf"
        elf.write_bytes(b"\x7fELF")
        fl.program(elf)
        spec = parse_banner(u.read_for(0.0))
        assert spec.chip == "rp2350" and TrainSpec.of(spec).steps_per_window == 10
        m.start()
        u.start()
        cur, bits = m.collect(0.35)           # 3.5 periods of 100 ms
        wins = parse_wins(u.stop())
        assert len(cur) == 35000 and len(bits) == 35000
        assert 2 <= len(wins) <= 4
        assert all(w.us == 50000 and w.steps == 10 for w in wins)
        r = A.analyze_repeat(cur, bits, TrainSpec.of(spec).markers, 10, 0, 50000)
        assert r.windows == 2                 # first window starts at sample 0, last is cut
        assert r.phases["forward"].e_uJ == pytest.approx(expected_phase_uJ()["forward"])
        cur2, _ = m.collect(0.35)
        assert len(cur2) == 35000                 # position advances, still periodic
        m.stop()


def test_program_requires_elf(tmp_path):
    with pytest.raises(FlashError):
        FakeBackend().flasher(ENTRY).program(tmp_path / "missing.elf")


def test_mode_unhealthy(monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    assert "unhealthy" in FakeBackend().health(ENTRY)


def test_mode_wrong_chip(monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "wrong-chip")
    assert FakeBackend().flasher(ENTRY).detect() == "rp2040"


def test_mode_no_d0(monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "no-d0")
    with FakeBackend().meter(ENTRY) as m:
        m.start()
        _, bits = m.collect(0.2)
        assert not A.has_activity(bits, MARKERS["window"])


def test_mode_spec_mismatch(monkeypatch, tmp_path):
    monkeypatch.setenv("RIG_FAKE_MODE", "spec-mismatch")
    be = FakeBackend()
    with be.uart(ENTRY) as u:
        elf = tmp_path / "fw.elf"; elf.write_bytes(b"x")
        be.flasher(ENTRY).program(elf)
        assert TrainSpec.of(parse_banner(u.read_for(0))).steps_per_window == 7


def test_off_log_written(_mode):
    be = FakeBackend()
    with be.meter(ENTRY) as m:
        m.power_on()
    be.force_off(ENTRY)
    assert _mode.read_text().splitlines() == ["off rig-f", "off rig-f"]


def test_fake_batch_eight_structure(monkeypatch):
    from rig.profiles.train_steps import analysis as A
    from rig.fake import FakeBackend
    from rig.registry import RigEntry
    from rig.uart import parse_banner
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    monkeypatch.setenv("RIG_FAKE_BATCH", "8")
    entry = RigEntry("rig-f", "rp2350", "P", "K", 1, {}, backend="fake")
    be = FakeBackend()
    st = be._st(entry)
    spec = parse_banner(st.banner())
    assert TrainSpec.of(spec).batch == 8
    cur, bits = st.take(len(st.cur) * 2)
    wins = A.find_windows(bits, 0)
    a, b = wins[0]
    assert len(A.phase_intervals(bits, 1, a, b)) == 80 and len(A.phase_intervals(bits, 3, a, b)) == 10
    lines = st.wins_between(0, len(st.cur) * 2)
    cyc = phase_cycles(parse_wins(lines), 10, 8, TrainSpec.of(spec).markers)
    assert cyc["forward"] == 2000 * 150 and cyc["optim"] == 500 * 150
