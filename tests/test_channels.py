import numpy as np
import pytest

from rig import channels as C
from rig.signals import DT_S, energy_uJ


def _trace():
    # 1000 samples; D0 high [100,300) and [500,700); D5 high [200,210) once;
    # D7 high from 900 to the end (clipped: no complete interval).
    bits = np.zeros(1000, dtype=np.uint8)
    bits[100:300] |= 1; bits[500:700] |= 1
    bits[200:210] |= 1 << 5
    bits[900:] |= 1 << 7
    cur = np.full(1000, 1000.0)
    cur[100:300] = 3000.0
    return cur, bits


def test_all_eight_channels_and_total_always_present():
    cur, bits = _trace()
    rows = C.channel_rows(cur, bits, {0: "window"}, repeat=0)
    assert [r["ch"] for r in rows] == [f"D{n}" for n in range(8)] + ["total"]
    assert rows[0]["name"] == "window" and rows[1]["name"] == ""


def test_complete_intervals_energy_and_first_rise():
    cur, bits = _trace()
    d0 = C.channel_rows(cur, bits, {}, 0)[0]
    assert d0["edges"] == 4 and d0["n_high"] == 2
    assert d0["t_high_us"] == pytest.approx(200 * DT_S * 1e6)
    assert d0["t_high_total_us"] == pytest.approx(400 * DT_S * 1e6)
    e1, e2 = energy_uJ(cur[100:300]), energy_uJ(cur[500:700])
    assert d0["e_high_uJ"] == pytest.approx((e1 + e2) / 2)
    assert d0["e_high_total_uJ"] == pytest.approx(e1 + e2)
    assert d0["i_high_uA"] == pytest.approx(2000.0)
    assert d0["duty_pct"] == pytest.approx(40.0)
    assert d0["t_first_rise_us"] == pytest.approx(100 * DT_S * 1e6)


def test_clipped_and_idle_channels_are_empty_not_zero():
    cur, bits = _trace()
    rows = C.channel_rows(cur, bits, {}, 0)
    d7, d1 = rows[7], rows[1]
    assert d7["edges"] == 1 and d7["n_high"] == 0
    assert d7["t_high_us"] == "" and d7["e_high_uJ"] == "" and d7["i_high_uA"] == ""
    assert d7["duty_pct"] == pytest.approx(10.0)
    assert d1["edges"] == 0 and d1["t_first_rise_us"] == ""


def test_total_row():
    cur, bits = _trace()
    tot = C.channel_rows(cur, bits, {}, 0)[-1]
    assert tot["e_high_total_uJ"] == pytest.approx(energy_uJ(cur))
    assert tot["i_high_uA"] == pytest.approx(float(cur.mean()))
    assert tot["t_high_total_us"] == pytest.approx(1000 * DT_S * 1e6)
    assert tot["n_high"] == "" and tot["edges"] == ""


def test_aggregate_is_median_counts_are_int_and_empties_skipped():
    cur, bits = _trace()
    r0 = C.channel_rows(cur, bits, {0: "window"}, 0)
    bits2 = bits.copy(); bits2[500:700] &= ~np.uint8(1)
    r1 = C.channel_rows(cur, bits2, {0: "window"}, 1)
    agg = C.aggregate_rows(r0 + r1)
    d0 = next(r for r in agg if r["ch"] == "D0")
    assert d0["repeat"] == "agg" and d0["name"] == "window"
    assert d0["n_high"] == 1 and isinstance(d0["n_high"], int)   # int(median(2, 1))
    d7 = next(r for r in agg if r["ch"] == "D7")
    assert d7["t_high_us"] == ""


def test_csv_roundtrip(tmp_path):
    cur, bits = _trace()
    rows = C.channel_rows(cur, bits, {5: "s5"}, 0)
    rows += C.aggregate_rows(rows)
    p = tmp_path / "channels.csv"
    C.write_channels_csv(p, rows)
    back = C.read_channels_csv(p)
    assert p.read_text().splitlines()[0] == ",".join(C.COLUMNS)
    assert back[5]["name"] == "s5" and back[5]["n_high"] == 1
    assert back[-1]["repeat"] == "agg"


def test_high_intervals_is_linear_and_matches_the_definition():
    """searchsorted instead of fall[fall > r] per rise: same pairs, also for a
    channel that starts high (fall before the first rise) and ends high."""
    import time
    from rig.signals import high_intervals
    ch = np.zeros(20, dtype=np.uint8)
    ch[0:3] = 1; ch[5:8] = 1; ch[10:11] = 1; ch[15:] = 1
    assert high_intervals(ch) == [(5, 8), (10, 11)]
    assert high_intervals(ch, offset=100) == [(105, 108), (110, 111)]
    fast = np.tile(np.array([0, 1], dtype=np.uint8), 300_000)     # 300k pulses
    t = time.perf_counter()
    assert len(high_intervals(fast)) == 299_999
    assert time.perf_counter() - t < 2.0
