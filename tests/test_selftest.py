import functools
import os
import stat

import pytest

from rig.channels import COLUMNS, analyze_trace
from rig.manifest import validate_bundle
from rig.registry import Registry, RigEntry
from rig.selftest import (SELFTEST_MAX_DURATION_S, SELFTEST_TIMEOUT_S, SPREAD_TOL_PCT,
                          SYNC_TOL_MS, check_selftest_job, check_selftest_runs,
                          frame_energy_uJ, selftest_manifest, spread_pct, sync_errors_ms,
                          write_selftest_bundle)
from rig.signals import N_SIGNALS, signal_name
from rig.synth import FRAME_MS, FRAMES, SYNC_GAP_MS, build_selftest_span, width_ms
from tests._elf import elf_header, write_elf

ENTRY = RigEntry("rig-a", "rp2350", "P", "K", 1, {})
BAND = RigEntry("rig-a", "rp2350", "P", "K", 1, {}, selftest_e_frame_uJ=(100.0, 200.0))
LOOSE = RigEntry("rig-a", "rp2040", "P", "K", 1, {}, selftest_spread_pct=1.0)
REGISTRY = Registry({"rig-a": ENTRY})
META = {"end_reason": "end", "job_status": "ok", "stream_gap_ms": 0.3, "duration_s": 2.0}


def ideal_rows(start_late_ms: float = 0.0, end_late_ms: float = 0.0,
               e7: float = 150.0) -> list[dict]:
    """channels.csv rows of a selftest span whose start cut lies start_late_ms
    after the firmware's !rig,start and whose end cut lies end_late_ms after its
    !rig,end (negative = early). Times relative to the start cut."""
    rise0 = (SYNC_GAP_MS - start_late_ms) * 1000.0
    rows, last_fall = [], 0.0
    for n in range(N_SIGNALS):
        w = width_ms(n) * 1000.0
        fall = rise0 + (FRAMES - 1) * FRAME_MS * 1000.0 + w
        last_fall = max(last_fall, fall)
        r = {c: "" for c in COLUMNS}
        r.update(schema=2, signal=signal_name(n), driven="yes", edges=2 * FRAMES,
                 n_high=FRAMES, t_high_us=w, t_high_total_us=FRAMES * w,
                 e_high_uJ=e7 if n == 7 else 10.0 * (n + 1), e_high_total_uJ=0.0,
                 i_high_uA=1000.0, duty_pct=1.0, t_first_rise_us=rise0, t_last_fall_us=fall)
        rows.append(r)
    total = {c: "" for c in COLUMNS}
    total.update(schema=2, signal="total",
                 t_high_total_us=last_fall + (SYNC_GAP_MS + end_late_ms) * 1000.0,
                 e_high_total_uJ=5000.0, i_high_uA=900.0)
    rows.append(total)
    return rows


def with_(rows: list[dict], signal: str, **vals) -> list[dict]:
    return [dict(r, **vals) if r["signal"] == signal else dict(r) for r in rows]


@functools.cache
def synth_rows() -> tuple:
    cur, bits = build_selftest_span()
    return tuple(analyze_trace(cur, bits, frozenset(range(N_SIGNALS))))


def test_constants():
    assert SYNC_TOL_MS == 20 and SPREAD_TOL_PCT == 0.5


def test_ideal_rows_pass():
    assert check_selftest_job(ideal_rows(), META) == []
    assert sync_errors_ms(ideal_rows()) == pytest.approx((0.0, 0.0))


def test_synthetic_span_passes_with_zero_sync_error():
    """build_selftest_span() is what the fake backend measures: SYNC_GAP_MS of
    idle before the first rise and after the last fall, i.e. ideal cuts."""
    rows = list(synth_rows())
    assert check_selftest_job(rows, META) == []
    assert sync_errors_ms(rows) == pytest.approx((0.0, 0.0), abs=0.01)


def test_sync_sign_convention_positive_is_late():
    assert sync_errors_ms(ideal_rows(start_late_ms=5.0, end_late_ms=-3.0)) == pytest.approx((5.0, -3.0))
    assert check_selftest_job(ideal_rows(start_late_ms=5.0, end_late_ms=-3.0), META) == []


def test_sync_at_the_limit_passes():
    assert check_selftest_job(ideal_rows(start_late_ms=20.0, end_late_ms=-20.0), META) == []


@pytest.mark.parametrize("start, end, msg", [
    (25.0, 0.0, "sync start error +25.0 ms"),
    (-21.0, 0.0, "sync start error -21.0 ms"),
    (0.0, 21.0, "sync end error +21.0 ms"),
    (0.0, -25.0, "sync end error -25.0 ms"),
])
def test_sync_beyond_limit_fails(start, end, msg):
    probs = check_selftest_job(ideal_rows(start_late_ms=start, end_late_ms=end), META)
    assert any(msg in p for p in probs), probs


@pytest.mark.parametrize("n_high", [FRAMES - 1, FRAMES + 1, 0])
def test_pulse_count_must_be_exact(n_high):
    probs = check_selftest_job(with_(ideal_rows(), "signal 3", n_high=n_high), META)
    assert any(f"signal 3: {n_high} complete pulses, expected {FRAMES}" in p for p in probs)


def test_swapped_signals_5_and_6_fail():
    rows = with_(with_(ideal_rows(), "signal 5", t_high_us=7000.0), "signal 6", t_high_us=6000.0)
    probs = check_selftest_job(rows, META)
    assert any(p.startswith("signal 5: pulse") for p in probs)
    assert any(p.startswith("signal 6: pulse") for p in probs)


@pytest.mark.parametrize("n, width_us, ok", [
    (0, 1019.0, True), (0, 1021.0, False),        # 1 ms: 1 % = 10 us < 20 us floor
    (7, 8079.0, True), (7, 8081.0, False),        # 8 ms: 1 % = 80 us
])
def test_width_tolerance(n, width_us, ok):
    probs = check_selftest_job(with_(ideal_rows(), signal_name(n), t_high_us=width_us), META)
    assert (probs == []) is ok, probs


def test_rises_not_together_fail():
    rise0 = ideal_rows()[0]["t_first_rise_us"]
    assert check_selftest_job(with_(ideal_rows(), "signal 4", t_first_rise_us=rise0 + 10.0), META) == []
    probs = check_selftest_job(with_(ideal_rows(), "signal 4", t_first_rise_us=rise0 + 20.0), META)
    assert any("common rise" in p for p in probs)


def test_undriven_and_missing_signals_fail():
    probs = check_selftest_job(with_(ideal_rows(), "signal 2", driven="no"), META)
    assert any("signal 2" in p and "not driven" in p for p in probs)
    rows = [r for r in ideal_rows() if r["signal"] != "signal 6"]
    assert any("signal 6: no row" in p for p in check_selftest_job(rows, META))


def test_end_reason_clamp_and_stream_gap_fail():
    probs = check_selftest_job(ideal_rows(), META | {"end_reason": "max_duration"})
    assert any("end_reason = max_duration" in p for p in probs)
    probs = check_selftest_job(ideal_rows(), META | {"end_cut_clamped_ms": 2.0})
    assert any("end cut clamped by 2.0 ms" in p for p in probs)
    probs = check_selftest_job(ideal_rows(), META | {"stream_gap_ms": 21.0})
    assert any("stream gap +21.0 ms" in p for p in probs)


def test_frame_energy_is_signal_7_median():
    assert frame_energy_uJ(ideal_rows(e7=123.0)) == 123.0
    assert frame_energy_uJ(with_(ideal_rows(), "signal 7", e_high_uJ="")) is None


def test_runs_pass():
    assert check_selftest_runs([150.0, 150.1, 149.9], ENTRY) == []


def test_spread_default_limit():
    e = [150.0 * (1 + 0.012 * (i % 2)) for i in range(10)]        # 0.596 %
    assert spread_pct(e) == pytest.approx(0.596, abs=0.001)
    probs = check_selftest_runs(e, ENTRY)
    assert any("spread" in p and "0.5 %" in p for p in probs)
    e2 = [150.0 * (1 + 0.008 * (i % 2)) for i in range(10)]       # 0.398 %
    assert check_selftest_runs(e2, ENTRY) == []


def test_spread_limit_per_rig():
    e = [150.0 * (1 + 0.012 * (i % 2)) for i in range(10)]        # 0.596 %
    assert check_selftest_runs(e, LOOSE) == []


def test_frame_band():
    assert check_selftest_runs([150.0, 150.0, 150.0], BAND) == []
    probs = check_selftest_runs([250.0, 250.0, 250.0], BAND)
    assert any("outside band [100.0, 200.0]" in p for p in probs)


def test_single_run_checks_band_but_not_spread():
    assert check_selftest_runs([150.0], ENTRY) == []
    assert any("outside band" in p for p in check_selftest_runs([250.0], BAND))


def test_band_is_for_arm_runs_only():
    """A rig's band is an Arm number; the spread limit holds for both."""
    assert check_selftest_runs([250.0] * 3, BAND, arch="riscv") == []
    assert any("spread" in p for p in check_selftest_runs([100.0, 150.0], BAND, arch="riscv"))


def test_no_energy_at_all_fails():
    assert check_selftest_runs([], ENTRY) == ["no run delivered a signal 7 energy"]


def _bundle(tmp_path):
    elf = tmp_path / "rig_selftest.elf"
    write_elf(elf)
    (tmp_path / "staging").mkdir()
    dest = tmp_path / "staging" / "leo" / "selftest-x"
    return write_selftest_bundle(dest, elf, ENTRY)


def test_manifest_is_one_span():
    m = selftest_manifest(ENTRY)
    assert m["measurement"] == {"max_duration_s": SELFTEST_MAX_DURATION_S,
                                "timeout_s": SELFTEST_TIMEOUT_S}
    assert m["rig"] == {"dut": "rp2350", "rig_id": "rig-a"}
    assert m["firmware"]["elf"] == "rig_selftest.elf" and m["firmware"]["config_id"] == "rig_selftest"


def test_write_bundle(tmp_path):
    b = _bundle(tmp_path)
    text = (b / "manifest.toml").read_text()
    assert "repeats" not in text and "n_steps" not in text
    assert (b / "rig_selftest.elf").read_bytes() == elf_header()
    m = validate_bundle(b, REGISTRY)         # the daemon must accept what we write
    assert m.rig_id == "rig-a" and m.start == "uart"
    assert m.max_duration_s == 10 and m.timeout_s == 60


def test_staging_user_dir_is_private(tmp_path):
    old = os.umask(0o022)
    try:
        _bundle(tmp_path)
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(tmp_path / "staging" / "leo").st_mode) == 0o700
