import numpy as np
import pytest

from rig.profiles.train_steps import analysis as A
from rig.synth import MARKERS, PHASE_US, Levels, build_period, expected_phase_uJ


def repeat_trace(periods=3, **kw):
    cur, bits = build_period(**kw)
    return np.tile(cur, periods), np.tile(bits, periods)


def test_energy_uJ_constant_current():
    cur = np.full(1000, 1000.0)          # 1 mA for 10 ms at 3.3 V = 33 uJ
    assert A.energy_uJ(cur) == pytest.approx(33.0)
    assert A.energy_mJ(cur) == pytest.approx(0.033)


def test_edges_and_channel():
    bits = np.array([0, 1, 1, 0, 2, 3], dtype=np.uint8)
    rise, fall = A.edges(A.channel(bits, 0))
    assert list(rise) == [1, 5] and list(fall) == [3]
    assert A.has_activity(bits, 1) and not A.has_activity(np.zeros(10, np.uint8), 0)
    assert not A.has_activity(np.ones(10, np.uint8), 0)


def test_find_windows_drops_partial():
    cur, bits = repeat_trace(periods=3)
    # cut into the middle of the first window and the middle of the last
    cut = bits[2500:-2500]
    wins = A.find_windows(cut, 0)
    assert len(wins) == 2
    assert all(b - a == 5000 for a, b in wins)


def test_golden_phase_energies():
    cur, bits = repeat_trace(periods=3)
    r = A.analyze_repeat(cur, bits, MARKERS, steps_per_window=10, repeat=0,
                         uart_window_us=50000)
    exp = expected_phase_uJ()
    assert r.windows == 2          # the window starting at sample 0 has no rising edge
    assert r.t_window_us == pytest.approx(50000)
    for name in PHASE_US:
        assert r.phases[name].n == 10
        assert r.phases[name].t_us == pytest.approx(PHASE_US[name])
        assert r.phases[name].e_uJ == pytest.approx(exp[name])
        assert r.phases[name].i_uA == pytest.approx(Levels().of(name))
    e_window = sum(exp.values()) * 10
    assert r.e_window_uJ == pytest.approx(e_window)
    assert r.e_step_uJ == pytest.approx(e_window / 10)
    assert r.uart_dt_pct == pytest.approx(0.0)
    assert r.samples == len(cur)


def test_uart_deviation_column():
    cur, bits = repeat_trace()
    r = A.analyze_repeat(cur, bits, MARKERS, 10, 0, uart_window_us=50100)
    assert r.uart_dt_pct == pytest.approx(100 * (50000 - 50100) / 50100)
    r2 = A.analyze_repeat(cur, bits, MARKERS, 10, 0, uart_window_us=None)
    assert np.isnan(r2.uart_dt_pct)


def test_edge_exactly_on_sample_boundary_and_offset():
    # Shift by one sample: window boundaries then never coincide with index 0.
    cur, bits = repeat_trace()
    r = A.analyze_repeat(cur[1:], bits[1:], MARKERS, 10, 0, None)
    assert r.windows == 2 and r.phases["optim"].e_uJ == pytest.approx(expected_phase_uJ()["optim"])


def test_missing_samples_shortens_window_not_phase_energy():
    cur, bits = repeat_trace()
    # drop 10 idle samples: phase integrals stay exact
    keep = np.ones(len(cur), bool)
    keep[5000:5010] = False
    r = A.analyze_repeat(cur[keep], bits[keep], MARKERS, 10, 0, None)
    assert r.phases["forward"].e_uJ == pytest.approx(expected_phase_uJ()["forward"])


def test_no_window_raises():
    cur, bits = repeat_trace()
    with pytest.raises(A.AnalysisError, match="window"):
        A.analyze_repeat(cur, np.zeros_like(bits), MARKERS, 10, 0, None)


def test_mutation_check_wrong_integration_is_caught():
    """Guard for the golden test itself: a wrong dt must fail the golden assertion."""
    cur, bits = repeat_trace()
    wrong = A.energy_uJ(cur[:200], dt_s=A.DT_S * 2)
    assert wrong != pytest.approx(A.energy_uJ(cur[:200]))


def test_aggregate_is_median():
    cur, bits = repeat_trace()
    rs = [A.analyze_repeat(cur * f, bits, MARKERS, 10, i, 50000) for i, f in enumerate((1.0, 1.1, 1.3))]
    agg = A.aggregate(rs)
    assert agg.repeat == -1
    assert agg.e_step_uJ == pytest.approx(rs[1].e_step_uJ)
    assert agg.phases["forward"].e_uJ == pytest.approx(rs[1].phases["forward"].e_uJ)
    assert agg.windows == 2


def test_build_period_batch_structure():
    from rig.synth import build_period
    from rig.profiles.train_steps import analysis as A
    cur, bits = build_period(steps=2, batch=3)
    # Prepend idle so the first window has a rise edge (as in test_results.py)
    bits = np.concatenate([[0] * 100, bits]).astype(np.uint8)
    wins = A.find_windows(bits, 0)
    assert len(wins) == 1
    a, b = wins[0]
    assert len(A.phase_intervals(bits, 1, a, b)) == 6      # forward: steps*batch
    assert len(A.phase_intervals(bits, 2, a, b)) == 6      # backward
    assert len(A.phase_intervals(bits, 3, a, b)) == 2      # optim: steps


def test_analyze_repeat_carries_cycles_and_aggregate_medians_them():
    from rig.synth import MARKERS, build_period
    from rig.profiles.train_steps import analysis as A
    cur, bits = build_period()
    idle = 5000
    cur = np.concatenate([[20000.0] * idle, cur, [20000.0] * idle, cur])
    bits = np.concatenate([[0] * idle, bits, [0] * idle, bits]).astype(np.uint8)
    r0 = A.analyze_repeat(cur, bits, MARKERS, 10, 0, None,
                          phase_cyc={"window": 7500000.0, "forward": 300000.0})
    r1 = A.analyze_repeat(cur, bits, MARKERS, 10, 1, None,
                          phase_cyc={"window": 7500010.0, "forward": 300020.0})
    r2 = A.analyze_repeat(cur, bits, MARKERS, 10, 2, None)
    assert r2.cyc == {}
    agg = A.aggregate([r0, r1])
    assert agg.cyc == {"window": 7500005.0, "forward": 300010.0}
    assert A.aggregate([r0, r2]).cyc == {"window": 7500000.0, "forward": 300000.0}
