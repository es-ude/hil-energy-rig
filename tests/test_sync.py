import numpy as np
import pytest

from rig.sync import OffsetEstimator, tx_time_s

DT = 1e-5
O_TRUE = 100.0          # monotonic time of sample 0


def _stream(est, rng, t_from, t_to, lat_min, lat_max, lost=0, o_true=O_TRUE):
    """Raw reads every 1..20 ms; each read holds the samples acquired up to
    t - latency (latency uniform in [lat_min, lat_max]). `lost` samples were
    dropped before t_from. A read whose latency jumped up delivers nothing new
    (the count never goes backwards). Returns the latencies used."""
    t, lats, last = t_from, [], 0
    while t < t_to:
        lat = rng.uniform(lat_min, lat_max)
        last = max(last, int(np.floor((t - lat - o_true) / DT)) - lost)
        est.add(t, last)
        lats.append((t, lat))
        t += rng.uniform(0.001, 0.020)
    return lats


def test_offset_is_upper_bound_within_min_latency_plus_dt():
    rng = np.random.default_rng(1)
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    lats = _stream(est, rng, O_TRUE + 1.0, O_TRUE + 10.0, 0.0005, 0.030)
    t_e = O_TRUE + 5.0
    lat_min = min(lat for t, lat in lats if abs(t - t_e) <= 2.0)
    o = est.offset(t_e)
    assert o >= O_TRUE                              # never earlier than the truth
    assert o - O_TRUE <= lat_min + DT + 1e-9
    assert 0 < est.spread(t_e) <= 0.030 + DT


def test_sample_at_maps_event_to_its_sample():
    rng = np.random.default_rng(2)
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    lats = _stream(est, rng, O_TRUE + 0.5, O_TRUE + 8.0, 0.0002, 0.010)
    s_true = 400_000                                # the DUT called rig_measure_start() here
    tx = tx_time_s("!rig,start")
    t_e = O_TRUE + s_true * DT + tx                 # last byte received, no CDC latency
    lat_min = min(lat for t, lat in lats if abs(t - t_e) <= 2.0)
    s = est.sample_at(t_e, tx)
    # early by the smallest read latency in the window (+ one sample of rounding)
    assert s_true - (lat_min + DT) / DT - 1 <= s <= s_true
    assert s_true - s < 0.001 / DT                  # well under a millisecond here


def test_event_sample_ahead_of_samples_received():
    """The pending-cut case: the line arrives before the samples of its moment
    were read, so the mapped index is beyond n_total of the last read."""
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    lat = 0.120                                     # fake backend's delivery lag
    for k in range(100):
        t = O_TRUE + 1.0 + k * 0.1
        est.add(t, round((t - lat - O_TRUE) / DT))
    t_e = O_TRUE + 5.05
    n_at_arrival = round((O_TRUE + 5.0 - lat - O_TRUE) / DT)    # last read before t_e
    s = est.sample_at(t_e)
    assert s == round((t_e - lat - O_TRUE) / DT)    # constant latency is not removable
    assert s > n_at_arrival


def test_exact_when_a_read_has_no_latency():
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    for k in range(50):
        t = O_TRUE + 1.0 + k * 0.01
        est.add(t, round((t - O_TRUE) / DT) - (0 if k == 20 else 300))
    assert est.offset(O_TRUE + 1.2) == pytest.approx(O_TRUE, abs=1e-9)
    assert est.sample_at(O_TRUE + 1.25) == 125_000


def test_lost_samples_raise_the_offset_after_the_gap():
    rng = np.random.default_rng(3)
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    _stream(est, rng, O_TRUE + 1.0, O_TRUE + 6.0, 0.0005, 0.002)
    _stream(est, rng, O_TRUE + 6.02, O_TRUE + 12.0, 0.0005, 0.002, lost=500)   # 5 ms lost
    gap = est.offset(O_TRUE + 10.0) - est.offset(O_TRUE + 3.0)
    assert gap == pytest.approx(0.005, abs=0.0015)


def test_window_bounds_the_reads_used():
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    est.add(O_TRUE + 1.0, round(1.0 / DT))          # o_k = O_TRUE (exact read)
    est.add(O_TRUE + 4.0, round(3.99 / DT))         # o_k = O_TRUE + 10 ms
    assert est.offset(O_TRUE + 5.0) == pytest.approx(O_TRUE + 0.01)   # first read outside
    assert est.offset(O_TRUE + 3.0) == pytest.approx(O_TRUE)          # both inside
    assert est.spread(O_TRUE + 3.0) == pytest.approx(0.01)
    with pytest.raises(ValueError, match="no meter read"):
        est.offset(O_TRUE + 7.0)


def test_ready_needs_a_read_at_or_after_the_event():
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    assert not est.ready(1.0)
    est.add(0.5, 0)
    assert not est.ready(1.0)
    est.add(1.0, 1000)
    assert est.ready(1.0)
    assert est.ready(0.2)


def test_old_reads_are_pruned():
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    for k in range(2001):
        t = O_TRUE + k * 0.01                       # 20 s of reads
        est.add(t, round((t - O_TRUE) / DT))
    assert len(est._reads) <= 4 * 2.0 / 0.01 + 1    # 4 windows retained
    assert est.offset(O_TRUE + 19.0) == pytest.approx(O_TRUE)
    with pytest.raises(ValueError):
        est.offset(O_TRUE + 5.0)                    # its reads are gone


def test_add_rejects_time_or_count_going_backwards():
    est = OffsetEstimator(dt_s=DT, window_s=2.0)
    est.add(2.0, 100)
    est.add(2.0, 100)                               # equal stamps are fine
    with pytest.raises(ValueError, match="stamp"):
        est.add(1.9, 200)
    with pytest.raises(ValueError, match="count"):
        est.add(2.1, 50)


def test_tx_time_counts_crlf_framing():
    assert tx_time_s("!rig,start") == pytest.approx((10 + 4) * 10 / 115200)
    assert tx_time_s("!rig,end", baud=9600) == pytest.approx((8 + 4) * 10 / 9600)
