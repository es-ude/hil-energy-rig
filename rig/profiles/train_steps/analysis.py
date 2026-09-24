"""Marker-driven energy integration (INTERFACE-419.md §5, spec §6 step 6)."""
from __future__ import annotations

import dataclasses
import statistics

import numpy as np

from ...signals import (DT_S, SAMPLE_RATE_HZ, VDD_V, channel, edges,  # noqa: F401
                        energy_mJ, energy_uJ, has_activity, high_intervals as _high_intervals)
from .records import WINDOW


class AnalysisError(ValueError):
    pass


def find_windows(bits: np.ndarray, ch: int) -> list[tuple[int, int]]:
    """(start, end) of complete high phases; clipped windows are dropped."""
    return _high_intervals(channel(bits, ch))


def phase_intervals(bits: np.ndarray, ch: int, lo: int, hi: int) -> list[tuple[int, int]]:
    """High intervals of `ch` inside the window [lo, hi). One sample of context
    on each side keeps phases whose edges coincide with the window edges (the
    first forward / last optim phase of every window); np.diff cannot see an
    edge at index 0 of a slice."""
    a = max(lo - 1, 0)
    iv = _high_intervals(channel(bits[a:hi + 1], ch), offset=a)
    return [(max(s, lo), min(e, hi)) for s, e in iv]


@dataclasses.dataclass(frozen=True)
class PhaseStat:
    n: int
    t_us: float
    e_uJ: float
    i_uA: float


@dataclasses.dataclass(frozen=True)
class RepeatResult:
    repeat: int
    windows: int
    t_window_us: float
    e_window_uJ: float
    e_step_uJ: float
    i_mean_uA: float
    samples: int
    uart_dt_pct: float
    phases: dict[str, PhaseStat]
    cyc: dict[str, float] = dataclasses.field(default_factory=dict)  # per-occurrence DWT cycles


def _median(xs: list[float]) -> float:
    return float(statistics.median(xs)) if xs else float("nan")


def analyze_repeat(cur: np.ndarray, bits: np.ndarray, markers: dict[str, int],
                   steps_per_window: int, repeat: int,
                   uart_window_us: float | None,
                   phase_cyc: dict[str, float] | None = None) -> RepeatResult:
    wins = find_windows(bits, markers[WINDOW])
    if not wins:
        raise AnalysisError(
            f"no complete window on D{markers[WINDOW]} in repeat {repeat}")
    t_win = _median([(b - a) * DT_S * 1e6 for a, b in wins])
    e_win = _median([energy_uJ(cur[a:b]) for a, b in wins])
    phases: dict[str, PhaseStat] = {}
    for name, ch in markers.items():
        if name == WINDOW:
            continue
        per_window = [phase_intervals(bits, ch, a, b) for a, b in wins]
        iv = [x for lst in per_window for x in lst]
        phases[name] = PhaseStat(
            n=int(_median([len(lst) for lst in per_window])) if iv else 0,
            t_us=_median([(b - a) * DT_S * 1e6 for a, b in iv]),
            e_uJ=_median([energy_uJ(cur[a:b]) for a, b in iv]),
            i_uA=_median([float(cur[a:b].mean()) for a, b in iv]),
        )
    dt_pct = (100.0 * (t_win - uart_window_us) / uart_window_us
              if uart_window_us else float("nan"))
    return RepeatResult(
        repeat=repeat, windows=len(wins), t_window_us=t_win, e_window_uJ=e_win,
        e_step_uJ=e_win / steps_per_window, i_mean_uA=float(np.mean(cur)),
        samples=int(len(cur)), uart_dt_pct=dt_pct, phases=phases,
        cyc=dict(phase_cyc or {}))


def aggregate(results: list[RepeatResult]) -> RepeatResult:
    """Median over repeats — the only thing comparisons are made on."""
    def med(attr):
        return _median([getattr(r, attr) for r in results])
    names = results[0].phases if results else {}
    phases = {
        n: PhaseStat(
            n=int(_median([r.phases[n].n for r in results])),
            t_us=_median([r.phases[n].t_us for r in results]),
            e_uJ=_median([r.phases[n].e_uJ for r in results]),
            i_uA=_median([r.phases[n].i_uA for r in results]))
        for n in names}
    cyc_names = {n for r in results for n in r.cyc}
    cyc = {n: _median([r.cyc[n] for r in results if n in r.cyc]) for n in cyc_names}
    return RepeatResult(
        repeat=-1, windows=int(med("windows")), t_window_us=med("t_window_us"),
        e_window_uJ=med("e_window_uJ"), e_step_uJ=med("e_step_uJ"),
        i_mean_uA=med("i_mean_uA"), samples=int(med("samples")),
        uart_dt_pct=med("uart_dt_pct"), phases=phases, cyc=cyc)
