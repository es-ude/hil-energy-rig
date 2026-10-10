"""channels.csv schema 2: the same statistics for every signal 0..7 plus a
`total` row (spec §8.1). Nothing here knows what a signal means.

The analysis streams over the (memory-mapped) trace in blocks of `block`
samples; per signal it carries the last level and the open high interval
(start index + current sum so far) across block borders, so the result does
not depend on the block size. Widths are integer sample counts kept as a
histogram (exact median, memory ∝ distinct widths). Per-interval energies are
kept exactly as float32 (4 B per pulse) up to MAX_EXACT_INTERVALS per signal;
beyond that the signal switches to a fixed log-spaced energy histogram
(E_HIST_PER_DECADE bins per decade, E_HIST_MIN_UJ..E_HIST_MAX_UJ), its
e_high_uJ median is then accurate to one bin width and the row says
e_high_median_approx = yes. Totals and widths stay exact in both cases."""
from __future__ import annotations

import csv
import pathlib

import numpy as np

from .signals import DT_S, N_SIGNALS, VDD_V, signal_name

SCHEMA = 2
ANALYSIS_BLOCK = 10_000_000
MAX_EXACT_INTERVALS = 10_000_000  # per signal; 40 MB of float32 energies at the limit
E_HIST_MIN_UJ = 1e-6
E_HIST_MAX_UJ = 1e9
E_HIST_PER_DECADE = 64            # one bin = 10**(1/64) - 1 ≈ 3.7 % relative width
COLUMNS = ["schema", "signal", "driven", "edges", "n_high", "t_high_us", "t_high_total_us",
           "e_high_uJ", "e_high_total_uJ", "i_high_uA", "duty_pct", "t_first_rise_us",
           "t_last_fall_us", "e_high_median_approx"]
_US = DT_S * 1e6                  # one sample in µs
_UJ = VDD_V * DT_S                # µA · samples -> µJ
# Bin 0: underflow (< E_HIST_MIN_UJ, incl. 0 and negative); 1.._E_NBINS-2: log
# bins; _E_NBINS-1: overflow (>= E_HIST_MAX_UJ). 962 int64 = 7.7 kB per signal.
_E_NBINS = round(np.log10(E_HIST_MAX_UJ / E_HIST_MIN_UJ)) * E_HIST_PER_DECADE + 2


def _row(signal: str, **vals) -> dict:
    r = {c: "" for c in COLUMNS}
    r.update(schema=SCHEMA, signal=signal, **vals)
    return r


def _median_of_histogram(hist: dict[int, int], k: int) -> float:
    """Exact median of k integers given as {value: count}."""
    vals = np.array(sorted(hist), dtype=np.int64)
    cum = np.cumsum([hist[int(v)] for v in vals])
    lo = vals[np.searchsorted(cum, (k - 1) // 2, side="right")]
    hi = vals[np.searchsorted(cum, k // 2, side="right")]
    return (int(lo) + int(hi)) / 2


def _energy_bins(e: np.ndarray) -> np.ndarray:
    """Histogram bin index of each energy in µJ (see _E_NBINS)."""
    e = np.asarray(e, dtype=np.float64)
    idx = np.zeros(len(e), dtype=np.int64)
    pos = e >= E_HIST_MIN_UJ
    k = np.floor(np.log10(e[pos] / E_HIST_MIN_UJ) * E_HIST_PER_DECADE).astype(np.int64) + 1
    idx[pos] = np.minimum(k, _E_NBINS - 1)
    return idx


def _energy_bin_value(i: int) -> float:
    """Representative energy of bin i: the geometric bin centre."""
    if i == 0:
        return 0.0
    if i == _E_NBINS - 1:
        return E_HIST_MAX_UJ
    return E_HIST_MIN_UJ * 10 ** ((i - 0.5) / E_HIST_PER_DECADE)


def _median_of_energy_bins(counts: np.ndarray, k: int) -> float:
    cum = np.cumsum(counts)
    lo = int(np.searchsorted(cum, (k - 1) // 2, side="right"))
    hi = int(np.searchsorted(cum, k // 2, side="right"))
    return (_energy_bin_value(lo) + _energy_bin_value(hi)) / 2


class _Signal:
    """Running statistics of one signal across blocks."""

    def __init__(self) -> None:
        self.last: int | None = None           # level of the previous sample
        self.open_start: int | None = None     # global index of a rise not yet fallen
        self.open_sum = 0.0                    # current sum from open_start to the block start
        self.edges = 0
        self.high = 0                          # high samples, clipped intervals included
        self.first_rise: int | None = None
        self.last_fall: int | None = None
        self.n_high = 0
        self.widths: dict[int, int] = {}       # width in samples -> count
        self.energies: list[np.ndarray] = []   # float32 µJ per complete interval, while exact
        self.e_hist: np.ndarray | None = None  # energy bin counts once n_high > MAX_EXACT_INTERVALS
        self.width_total = 0
        self.sum_total = 0.0                   # µA · samples, float64, not from the float32 list

    def feed(self, lvl: np.ndarray, cs: np.ndarray, s: int) -> None:
        """lvl: 0/1 int8 of this block; cs: float64 cumsum of the block's
        current with a leading 0 (len(lvl) + 1); s: global index of lvl[0]."""
        n = len(lvl)
        if self.last is None:
            d, base = np.diff(lvl), 1          # no edge can be seen at sample 0
        else:
            d, base = np.diff(lvl, prepend=np.int8(self.last)), 0
        rise = np.flatnonzero(d > 0) + base    # local index of the first high sample
        fall = np.flatnonzero(d < 0) + base    # local index of the first low sample
        self.edges += len(rise) + len(fall)
        self.high += int(np.count_nonzero(lvl))
        if self.first_rise is None and len(rise):
            self.first_rise = s + int(rise[0])
        if len(fall):
            self.last_fall = s + int(fall[-1])
        if self.open_start is not None:
            if len(fall):                      # edges alternate: fall[0] < every rise
                f0 = int(fall[0])
                self._add(np.array([s + f0 - self.open_start]),
                          np.array([self.open_sum + cs[f0]]))
                fall = fall[1:]
                self.open_start = None
            else:
                self.open_sum += float(cs[n])
        # A fall before the first rise ends an interval clipped at the span
        # start (or the one just closed above); searchsorted skips it.
        idx = np.searchsorted(fall, rise, side="right")
        ok = idx < len(fall)
        r, f = rise[ok], fall[idx[ok]]
        if len(r):
            self._add(f - r, cs[f] - cs[r])
        if len(rise) and not ok[-1]:           # the last rise is still high at the block end
            self.open_start = s + int(rise[-1])
            self.open_sum = float(cs[n] - cs[rise[-1]])
        self.last = int(lvl[-1])

    def _add(self, widths: np.ndarray, sums: np.ndarray) -> None:
        for w, c in zip(*(a.tolist() for a in np.unique(widths, return_counts=True))):
            self.widths[w] = self.widths.get(w, 0) + c
        e = (sums * _UJ).astype(np.float32)
        self.n_high += len(widths)
        self.width_total += int(widths.sum())
        self.sum_total += float(sums.sum())
        if self.e_hist is not None:
            self.e_hist += np.bincount(_energy_bins(e), minlength=_E_NBINS)
            return
        self.energies.append(e)
        if self.n_high > MAX_EXACT_INTERVALS:  # switch: move every exact value into the histogram
            self.e_hist = np.zeros(_E_NBINS, dtype=np.int64)
            for chunk in self.energies:
                self.e_hist += np.bincount(_energy_bins(chunk), minlength=_E_NBINS)
            self.energies = []

    def row(self, name: str, driven: bool, n_samples: int) -> dict:
        vals: dict = {"driven": "yes" if driven else "no", "edges": self.edges,
                      "n_high": self.n_high,
                      "duty_pct": 100.0 * self.high / n_samples if n_samples else ""}
        if self.first_rise is not None:
            vals["t_first_rise_us"] = self.first_rise * _US
        if self.last_fall is not None:
            vals["t_last_fall_us"] = self.last_fall * _US
        if self.n_high:
            if self.e_hist is None:
                # Fresh copy from concatenate, so the in-place partition is safe.
                e = np.concatenate(self.energies)
                e_med, approx = float(np.median(e, overwrite_input=True)), "no"
            else:
                e_med, approx = _median_of_energy_bins(self.e_hist, self.n_high), "yes"
            vals.update(t_high_us=_median_of_histogram(self.widths, self.n_high) * _US,
                        t_high_total_us=self.width_total * _US,
                        e_high_uJ=e_med,
                        e_high_total_uJ=self.sum_total * _UJ,
                        i_high_uA=self.sum_total / self.width_total,
                        e_high_median_approx=approx)
        return _row(name, **vals)


def analyze_trace(cur, bits, driven: frozenset[int], block: int = ANALYSIS_BLOCK) -> list[dict]:
    """One row per signal 0..7 plus `total`. Times are relative to sample 0
    (the measurement start); intervals clipped at the span ends are not
    counted. `cur`/`bits` may be memmaps; at most `block` samples of each are
    read into memory at a time."""
    if len(cur) != len(bits):
        raise ValueError(f"trace length mismatch: {len(cur)} current vs {len(bits)} bits samples")
    if block < 1:
        raise ValueError(f"block must be >= 1, got {block}")
    n_samples = len(cur)
    sig = [_Signal() for _ in range(N_SIGNALS)]
    total = 0.0
    for s in range(0, n_samples, block):
        c = np.asarray(cur[s:s + block])
        b = np.asarray(bits[s:s + block], dtype=np.uint8)
        # One float64 prefix sum per block, shared by all eight signals:
        # interval sum = cs[end] - cs[start].
        cs = np.empty(len(c) + 1, dtype=np.float64)
        cs[0] = 0.0
        np.cumsum(c, dtype=np.float64, out=cs[1:])
        total += float(cs[-1])
        for n, acc in enumerate(sig):
            acc.feed(((b >> n) & 1).astype(np.int8), cs, s)
    rows = [acc.row(signal_name(n), n in driven, n_samples) for n, acc in enumerate(sig)]
    rows.append(_row("total", e_high_total_uJ=total * _UJ,
                     t_high_total_us=n_samples * _US,
                     i_high_uA=total / n_samples if n_samples else ""))
    return rows


def write_channels_csv(path: pathlib.Path, rows: list[dict]) -> None:
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)


def _typed(v: str):
    if v == "":
        return ""
    for cast in (int, float):
        try:
            return cast(v)
        except ValueError:
            pass
    return v


def read_channels_csv(path: pathlib.Path) -> list[dict]:
    with path.open(newline="") as fh:
        return [{k: _typed(v) for k, v in r.items()} for r in csv.DictReader(fh)]
