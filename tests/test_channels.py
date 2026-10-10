import numpy as np
import pytest

from rig import channels as C
from rig import signals as S
from rig.signals import DT_S, channel, edges, energy_uJ, high_intervals

US = DT_S * 1e6
NAMES = [f"signal {n}" for n in range(8)]
BIN_REL = 10 ** (1 / 64) - 1          # relative width of one energy histogram bin


def _reference(cur, bits, driven):
    """In-memory definition of channels.csv schema 2 on the whole trace
    (exact medians; valid while no signal exceeds MAX_EXACT_INTERVALS)."""
    cur = np.asarray(cur, dtype=np.float64)
    bits = np.asarray(bits)
    rows = []
    for n in range(8):
        ch = channel(bits, n)
        rise, fall = edges(ch)
        iv = high_intervals(ch)
        r = {c: "" for c in C.COLUMNS}
        r.update(schema=2, signal=f"signal {n}", driven="yes" if n in driven else "no",
                 edges=int(len(rise) + len(fall)), n_high=len(iv),
                 duty_pct=100.0 * float(ch.mean()) if len(ch) else "")
        if len(rise):
            r["t_first_rise_us"] = float(rise[0]) * US
        if len(fall):
            r["t_last_fall_us"] = float(fall[-1]) * US
        if iv:
            w = [b - a for a, b in iv]
            e = [energy_uJ(cur[a:b]) for a, b in iv]
            r.update(t_high_us=float(np.median(w)) * US, t_high_total_us=float(sum(w)) * US,
                     e_high_uJ=float(np.median(e)), e_high_total_uJ=float(sum(e)),
                     i_high_uA=float(np.concatenate([cur[a:b] for a, b in iv]).mean()),
                     e_high_median_approx="no")
        rows.append(r)
    tot = {c: "" for c in C.COLUMNS}
    tot.update(schema=2, signal="total", e_high_total_uJ=energy_uJ(cur),
               t_high_total_us=len(cur) * US, i_high_uA=float(cur.mean()) if len(cur) else "")
    rows.append(tot)
    return rows


def _assert_rows_equal(got, want, skip=()):
    assert [r["signal"] for r in got] == [r["signal"] for r in want]
    for g, w in zip(got, want):
        assert list(g) == C.COLUMNS
        for k in C.COLUMNS:
            if k in skip:
                continue
            if isinstance(w[k], float):
                assert g[k] == pytest.approx(w[k], rel=1e-6, abs=1e-9), (w["signal"], k)
            else:
                assert g[k] == w[k], (w["signal"], k)
                assert type(g[k]) is type(w[k]), (w["signal"], k)


def _pulse_train(rng, n):
    """Independent random run lengths per signal (1..40 samples), so pulses
    start, end and straddle at arbitrary block borders, plus random current."""
    bits = np.zeros(n, dtype=np.uint8)
    for sig in range(8):
        level, i = int(rng.integers(0, 2)), 0
        while i < n:
            run = int(rng.integers(1, 41))
            if level:
                bits[i:i + run] |= np.uint8(1 << sig)
            level ^= 1
            i += run
    cur = rng.uniform(50.0, 5000.0, n).astype(np.float32)
    return cur, bits


def _trace():
    # 1000 samples; signal 0 high [100,300) and [500,700); signal 5 high
    # [200,210) once; signal 7 high from 900 to the end (clipped).
    bits = np.zeros(1000, dtype=np.uint8)
    bits[100:300] |= 1; bits[500:700] |= 1
    bits[200:210] |= 1 << 5
    bits[900:] |= 1 << 7
    cur = np.full(1000, 1000.0, dtype=np.float32)
    cur[100:300] = 3000.0
    return cur, bits


def _comb(n_pulses, width=2, period=4, start=1):
    """Level array with n_pulses complete pulses of `width` samples."""
    ch = np.zeros(start + n_pulses * period + 1, dtype=np.uint8)
    for k in range(n_pulses):
        a = start + k * period
        ch[a:a + width] = 1
    return ch


def test_signal_helpers():
    assert S.N_SIGNALS == 8
    assert [S.signal_name(n) for n in range(8)] == NAMES
    with pytest.raises(ValueError):
        S.signal_name(8)
    with pytest.raises(ValueError):
        S.signal_name(-1)
    assert not hasattr(S, "has_activity")


def test_rows_columns_and_names():
    cur, bits = _trace()
    rows = C.analyze_trace(cur, bits, frozenset({0, 3}))
    assert C.SCHEMA == 2 and C.ANALYSIS_BLOCK == 10_000_000
    assert C.MAX_EXACT_INTERVALS == 10_000_000
    assert C.COLUMNS[-1] == "e_high_median_approx" and len(C.COLUMNS) == 14
    assert [r["signal"] for r in rows] == NAMES + ["total"]
    assert all(list(r) == C.COLUMNS and r["schema"] == 2 for r in rows)
    assert [r["driven"] for r in rows] == ["yes", "no", "no", "yes", "no", "no", "no", "no", ""]
    assert [r["e_high_median_approx"] for r in rows] == \
        ["no", "", "", "", "", "no", "", "", ""]
    assert "repeat" not in C.COLUMNS
    assert not hasattr(C, "channel_rows") and not hasattr(C, "aggregate_rows")


def test_complete_intervals_energy_first_rise_last_fall():
    cur, bits = _trace()
    s0 = C.analyze_trace(cur, bits, frozenset())[0]
    assert s0["edges"] == 4 and s0["n_high"] == 2
    assert s0["t_high_us"] == pytest.approx(200 * US)
    assert s0["t_high_total_us"] == pytest.approx(400 * US)
    e1, e2 = energy_uJ(cur[100:300]), energy_uJ(cur[500:700])
    assert s0["e_high_uJ"] == pytest.approx((e1 + e2) / 2)
    assert s0["e_high_total_uJ"] == pytest.approx(e1 + e2)
    assert s0["e_high_median_approx"] == "no"
    assert s0["i_high_uA"] == pytest.approx(2000.0)
    assert s0["duty_pct"] == pytest.approx(40.0)
    assert s0["t_first_rise_us"] == pytest.approx(100 * US)
    assert s0["t_last_fall_us"] == pytest.approx(700 * US)


def test_exact_integer_median_of_even_count():
    bits = np.zeros(100, dtype=np.uint8)
    bits[10:13] = 1; bits[20:24] = 1          # widths 3 and 4 -> median 3.5 samples
    rows = C.analyze_trace(np.ones(100, np.float32), bits, frozenset({0}), block=7)
    assert rows[0]["t_high_us"] == 3.5 * US
    assert rows[0]["n_high"] == 2 and isinstance(rows[0]["n_high"], int)


def test_signal_never_high():
    cur, bits = _trace()
    s1 = C.analyze_trace(cur, bits, frozenset({1}))[1]
    assert s1["driven"] == "yes"
    assert s1["edges"] == 0 and s1["n_high"] == 0 and s1["duty_pct"] == 0.0
    for k in ("t_high_us", "t_high_total_us", "e_high_uJ", "e_high_total_uJ", "i_high_uA",
              "t_first_rise_us", "t_last_fall_us", "e_high_median_approx"):
        assert s1[k] == "", k


@pytest.mark.parametrize("block", [1, 7, 64, 10**6])
def test_clipped_at_both_span_ends_not_counted(block):
    # signal 2: high at sample 0 (clipped), one complete pulse, high at the end (clipped);
    # signal 4: high for the whole span (no edge at all).
    bits = np.zeros(100, dtype=np.uint8)
    bits[0:10] |= 1 << 2; bits[20:30] |= 1 << 2; bits[90:] |= 1 << 2
    bits[:] |= 1 << 4
    cur = np.full(100, 500.0, dtype=np.float32)
    rows = C.analyze_trace(cur, bits, frozenset({2, 4}), block=block)
    s2, s4 = rows[2], rows[4]
    assert s2["edges"] == 4 and s2["n_high"] == 1
    assert s2["t_high_us"] == pytest.approx(10 * US)
    assert s2["e_high_uJ"] == pytest.approx(energy_uJ(cur[20:30]))
    assert s2["duty_pct"] == pytest.approx(30.0)
    assert s2["t_first_rise_us"] == pytest.approx(20 * US)
    assert s2["t_last_fall_us"] == pytest.approx(30 * US)
    assert s4["edges"] == 0 and s4["n_high"] == 0 and s4["duty_pct"] == pytest.approx(100.0)
    assert s4["t_high_us"] == "" and s4["t_first_rise_us"] == ""


def test_total_row():
    cur = np.full(1000, 1000.0, dtype=np.float32)    # 1 mA for 10 ms at 3.3 V = 33 µJ
    bits = np.zeros(1000, dtype=np.uint8)
    tot = C.analyze_trace(cur, bits, frozenset(range(8)), block=64)[-1]
    assert tot["signal"] == "total" and tot["schema"] == 2
    assert tot["e_high_total_uJ"] == pytest.approx(33.0)
    assert tot["t_high_total_us"] == pytest.approx(10_000.0)
    assert tot["i_high_uA"] == pytest.approx(1000.0)
    for k in ("driven", "edges", "n_high", "t_high_us", "e_high_uJ", "duty_pct",
              "t_first_rise_us", "t_last_fall_us", "e_high_median_approx"):
        assert tot[k] == "", k


def test_empty_trace():
    rows = C.analyze_trace(np.empty(0, np.float32), np.empty(0, np.uint8), frozenset({0}))
    assert [r["signal"] for r in rows] == NAMES + ["total"]
    s0, tot = rows[0], rows[-1]
    assert s0["driven"] == "yes" and s0["edges"] == 0 and s0["n_high"] == 0
    assert s0["duty_pct"] == "" and s0["t_high_us"] == ""
    assert tot["e_high_total_uJ"] == 0.0 and tot["t_high_total_us"] == 0.0
    assert tot["i_high_uA"] == ""
    _assert_rows_equal(rows, _reference(np.empty(0, np.float32), np.empty(0, np.uint8),
                                        frozenset({0})))


@pytest.mark.parametrize("seed", [0, 1, 2])
@pytest.mark.parametrize("block", [1, 7, 64, 10**6])
def test_streaming_equals_in_memory_reference(seed, block):
    rng = np.random.default_rng(seed)
    cur, bits = _pulse_train(rng, 400 if block == 1 else 5000)
    driven = frozenset({0, 2, 7})
    _assert_rows_equal(C.analyze_trace(cur, bits, driven, block=block),
                       _reference(cur, bits, driven))


def test_streaming_over_memmaps(tmp_path):
    cur, bits = _pulse_train(np.random.default_rng(7), 20_000)
    np.save(tmp_path / "cur.npy", cur)
    np.save(tmp_path / "bits.npy", bits)
    mc = np.load(tmp_path / "cur.npy", mmap_mode="r")
    mb = np.load(tmp_path / "bits.npy", mmap_mode="r")
    _assert_rows_equal(C.analyze_trace(mc, mb, frozenset(), block=4096),
                       _reference(cur, bits, frozenset()))


def test_pulse_spanning_many_blocks():
    bits = np.zeros(10_000, dtype=np.uint8)
    bits[5:9_990] = 1 << 6                            # one pulse across ~1400 blocks of 7
    cur = np.random.default_rng(3).uniform(1.0, 2.0, 10_000).astype(np.float32)
    s6 = C.analyze_trace(cur, bits, frozenset(), block=7)[6]
    assert s6["n_high"] == 1 and s6["edges"] == 2
    assert s6["t_high_us"] == pytest.approx(9_985 * US)
    assert s6["e_high_uJ"] == pytest.approx(energy_uJ(cur[5:9_990].astype(np.float64)), rel=1e-6)


@pytest.mark.parametrize("block", [7, 10**6])
def test_energy_median_exact_up_to_the_limit_then_approx(monkeypatch, block):
    # signal 0: exactly MAX_EXACT_INTERVALS pulses -> exact; signal 1: one more -> histogram.
    monkeypatch.setattr(C, "MAX_EXACT_INTERVALS", 100)
    s0, s1 = _comb(100), _comb(101)
    bits = np.zeros(len(s1), dtype=np.uint8)
    bits[:len(s0)] |= s0
    bits |= s1 << 1
    cur = np.full(len(bits), 1000.0, dtype=np.float32)
    rows = C.analyze_trace(cur, bits, frozenset({0, 1}), block=block)
    assert rows[0]["n_high"] == 100 and rows[0]["e_high_median_approx"] == "no"
    assert rows[1]["n_high"] == 101 and rows[1]["e_high_median_approx"] == "yes"
    assert rows[0]["e_high_uJ"] == pytest.approx(energy_uJ(cur[1:3]))
    assert rows[1]["e_high_uJ"] == pytest.approx(energy_uJ(cur[1:3]), rel=BIN_REL)
    assert rows[1]["e_high_uJ"] != pytest.approx(energy_uJ(cur[1:3]), rel=1e-6)
    assert rows[1]["t_high_us"] == 2 * US                       # widths stay exact
    assert rows[-1]["e_high_median_approx"] == ""


@pytest.mark.parametrize("seed", [0, 1])
@pytest.mark.parametrize("block", [64, 10**6])
def test_histogram_median_within_one_bin_width_everything_else_exact(monkeypatch, seed, block):
    cur, bits = _pulse_train(np.random.default_rng(seed), 20_000)   # ~490 intervals/signal
    want = _reference(cur, bits, frozenset({3}))
    monkeypatch.setattr(C, "MAX_EXACT_INTERVALS", 100)
    got = C.analyze_trace(cur, bits, frozenset({3}), block=block)
    _assert_rows_equal(got, want, skip=("e_high_uJ", "e_high_median_approx"))
    for g, w in zip(got[:8], want[:8]):
        assert w["n_high"] > 100
        assert g["e_high_median_approx"] == "yes"
        assert abs(g["e_high_uJ"] - w["e_high_uJ"]) <= w["e_high_uJ"] * BIN_REL, g["signal"]
        assert g["t_high_us"] == w["t_high_us"]                 # exact, not approx
    assert got[-1]["e_high_median_approx"] == ""


@pytest.mark.parametrize("block", [7, 10**6])
def test_switch_keeps_the_exact_energies_seen_so_far(monkeypatch, block):
    # 150 pulses at 3 mA, then 100 at 1 mA: median is a 3 mA pulse. Dropping
    # the exact values at the switch would leave 50 high vs 100 low -> 1 mA.
    monkeypatch.setattr(C, "MAX_EXACT_INTERVALS", 100)
    ch = _comb(250, width=4, period=8)
    cur = np.full(len(ch), 1000.0, dtype=np.float32)
    cur[:1 + 150 * 8] = 3000.0
    s = C.analyze_trace(cur, ch, frozenset({0}), block=block)[0]
    assert s["n_high"] == 250 and s["e_high_median_approx"] == "yes"
    high = energy_uJ(np.full(4, 3000.0))
    assert abs(s["e_high_uJ"] - high) <= high * BIN_REL
    assert s["e_high_total_uJ"] == pytest.approx(150 * high + 100 * energy_uJ(np.full(4, 1000.0)))


def test_histogram_memory_is_bounded_and_zero_energy_underflows(monkeypatch):
    monkeypatch.setattr(C, "MAX_EXACT_INTERVALS", 100)
    ch = _comb(1000).astype(np.int8)
    acc = C._Signal()
    zero = np.zeros(len(ch) + 1)                      # cumsum of zero current
    for s in range(0, len(ch), 64):
        acc.feed(ch[s:s + 64], zero[s:s + 65] - zero[s], s)
    assert acc.n_high == 1000 and acc.energies == []
    assert acc.e_hist.shape == (C._E_NBINS,) and int(acc.e_hist.sum()) == 1000
    assert int(acc.e_hist[0]) == 1000                 # 0 µJ -> underflow bin
    r = acc.row("signal 0", True, len(ch))
    assert r["e_high_uJ"] == 0.0 and r["e_high_median_approx"] == "yes"


def test_bad_input_is_rejected():
    with pytest.raises(ValueError, match="length"):
        C.analyze_trace(np.zeros(10, np.float32), np.zeros(9, np.uint8), frozenset())
    with pytest.raises(ValueError, match="block"):
        C.analyze_trace(np.zeros(10, np.float32), np.zeros(10, np.uint8), frozenset(), block=0)


def test_csv_roundtrip(tmp_path):
    cur, bits = _trace()
    rows = C.analyze_trace(cur, bits, frozenset({5}))
    p = tmp_path / "channels.csv"
    C.write_channels_csv(p, rows)
    back = C.read_channels_csv(p)
    assert p.read_text().splitlines()[0] == ",".join(C.COLUMNS)
    assert back[5]["signal"] == "signal 5" and back[5]["driven"] == "yes"
    assert back[5]["n_high"] == 1 and back[5]["schema"] == 2
    assert back[5]["e_high_median_approx"] == "no"
    assert back[-1]["signal"] == "total" and back[-1]["edges"] == ""


def test_high_intervals_is_linear_and_matches_the_definition():
    """searchsorted instead of fall[fall > r] per rise: same pairs, also for a
    signal that starts high (fall before the first rise) and ends high."""
    import time
    ch = np.zeros(20, dtype=np.uint8)
    ch[0:3] = 1; ch[5:8] = 1; ch[10:11] = 1; ch[15:] = 1
    assert high_intervals(ch) == [(5, 8), (10, 11)]
    assert high_intervals(ch, offset=100) == [(105, 108), (110, 111)]
    fast = np.tile(np.array([0, 1], dtype=np.uint8), 300_000)     # 300k pulses
    t = time.perf_counter()
    assert len(high_intervals(fast)) == 299_999
    assert time.perf_counter() - t < 2.0
