"""rigctl check: generic plausibility verdict for a finished benchmark job
(spec §6.3). Stricter, firmware-specific bands live in selftest.py.

Some measurements are legitimately absent and are skipped: cycle counts (the
RP2040 has no DWT counter) and the loss series (the selftest does not report
one). The window accuracy (meta.toml acc_first/acc_last) is never judged: at
8 samples per window it is information, not evidence. A missing UART duration is not in that class -- it means no win lines
arrived, so §6.3's |uart_dt_pct| <= 0.1 could not be verified at all."""
from __future__ import annotations

import csv
import pathlib

from .analysis import SAMPLE_RATE_HZ
from .profiles.train_steps.records import WINDOW as WINDOW_MARKER, WinLine, expected_occurrences, parse_wins

MIN_WINDOWS = 3
UART_DT_MAX_PCT = 0.1
CYC_TOL_PCT = 0.5
# t_us comes from the PPK2 at 100 kHz, so it is quantized to 10 us: below two
# sample periods a percentage band would flag the sampling grid, not the DUT.
CYC_TOL_MIN_US = 2 * 1e6 / SAMPLE_RATE_HZ
BALANCE_TOL = 1.01


def read_uart_csv(path: pathlib.Path) -> dict[int, list[WinLine]]:
    """uart.csv (repeat, line) -> win lines per repeat, in file order."""
    by_rep: dict[int, list[str]] = {}
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            # A short row gives None for the missing cells (DictReader); a long
            # one puts the extras under the None key and keeps the named ones.
            # Skip whatever has no usable 'line': a truncated uart.csv is not a crash.
            line = row.get("line")
            if not isinstance(line, str):
                continue
            try:
                by_rep.setdefault(int(row["repeat"]), []).append(line)
            except (KeyError, TypeError, ValueError):
                continue
    return {rep: parse_wins(lines) for rep, lines in by_rep.items()}


def _num(v) -> float | None:
    return None if v == "" or v is None else float(v)


def check_job(rows: list[dict], meta: dict,
              wins_by_repeat: dict[int, list[WinLine]]) -> list[str]:
    problems: list[str] = []
    steps = int(meta["steps_per_window"])
    batch = int(meta.get("batch", 1))
    clk = float(meta["sys_clk_khz"])
    reps = sorted({r["repeat"] for r in rows if r["repeat"] != "agg"})
    if not reps:
        return ["no repeats in energy.csv"]
    phase_names = [n for n in meta["markers"] if n != WINDOW_MARKER]

    for rep in reps:
        rr = [r for r in rows if r["repeat"] == rep]
        win = next((r for r in rr if r["phase"] == WINDOW_MARKER), None)
        if win is None:
            problems.append(f"repeat {rep}: no window row")
            continue
        if int(win["n"]) < MIN_WINDOWS:
            problems.append(f"repeat {rep}: {win['n']} windows, need >= {MIN_WINDOWS}")
        # An empty cell means the firmware sent no win lines, so there is no UART
        # evidence at all -- unlike the missing cycle counter (RP2040 has no DWT)
        # and the missing loss (the selftest reports none), which are legitimate
        # skips, a job without the cross-check must not pass.
        dt = _num(win.get("uart_dt_pct"))
        if dt is None:
            problems.append(f"repeat {rep}: no UART cross-check "
                            "(no win lines received; uart_dt_pct empty)")
        elif abs(dt) > UART_DT_MAX_PCT:
            problems.append(f"repeat {rep}: marker window deviates {dt:+.3f} % from UART "
                            f"(limit {UART_DT_MAX_PCT} %)")
        e_phases = 0.0
        for name in phase_names:
            row = next((r for r in rr if r["phase"] == name), None)
            if row is None or row["n"] == "" or int(row["n"]) == 0:
                problems.append(f"repeat {rep}: {name}: no occurrences")
                continue
            n, exp = int(row["n"]), expected_occurrences(name, steps, batch)
            if n != exp:
                problems.append(f"repeat {rep}: {name}: {n} per window, expected {exp}")
            t_us, cyc, e = _num(row["t_us"]), _num(row.get("cyc")), _num(row["e_uJ"])
            if cyc and t_us:                      # 0 = no cycle counter, not a measurement
                us_from_cyc = cyc * 1000.0 / clk
                tol = max(t_us * CYC_TOL_PCT / 100, CYC_TOL_MIN_US)
                if abs(us_from_cyc - t_us) > tol:
                    problems.append(f"repeat {rep}: {name}: cycles say {us_from_cyc:.1f} us, "
                                    f"marker says {t_us:.1f} us (limit {tol:.1f} us = "
                                    f"max({CYC_TOL_PCT} %, {CYC_TOL_MIN_US:.0f} us))")
            if e is not None:
                e_phases += e * n
        e_win = _num(win["e_uJ"])
        if e_win and e_phases > e_win * BALANCE_TOL:
            problems.append(f"repeat {rep}: energy balance: phases sum to {e_phases:.1f} uJ, "
                            f"window is {e_win:.1f} uJ")
    problems += loss_trend(wins_by_repeat)
    return problems


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs)


def loss_trend(wins_by_repeat: dict[int, list[WinLine]]) -> list[str]:
    """The window loss is a small-batch mean (8 samples at one step per window)
    and rises as often as it falls from one window to the next, so a per-repeat
    last < first is a coin toss. Judge the job: the mean window loss of the last
    repeat must be below that of the first. With a single repeat, compare its
    second half with its first. Repeats with fewer than MIN_WINDOWS losses are
    left out; no losses at all (the selftest) is a skip."""
    per_rep = {rep: [w.loss for w in wins if w.loss is not None]
               for rep, wins in sorted(wins_by_repeat.items())}
    per_rep = {rep: ls for rep, ls in per_rep.items() if len(ls) >= MIN_WINDOWS}
    if not per_rep:
        return []
    reps = list(per_rep)
    if len(reps) >= 2:
        first, last = _mean(per_rep[reps[0]]), _mean(per_rep[reps[-1]])
        if not last < first:
            return [f"loss did not decrease across the job (mean {first:.4g} in repeat "
                    f"{reps[0]} -> {last:.4g} in repeat {reps[-1]})"]
        return []
    ls = per_rep[reps[0]]
    h = len(ls) // 2
    first, last = _mean(ls[:h]), _mean(ls[-h:])
    if not last < first:
        return [f"repeat {reps[0]}: loss did not decrease ({first:.4g} -> {last:.4g}, "
                f"halves of {len(ls)} windows)"]
    return []
