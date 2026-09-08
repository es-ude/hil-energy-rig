"""Result files written into <job>/results/ (spec §4)."""
from __future__ import annotations

import csv
import math
import pathlib

import numpy as np
import tomli_w

from .analysis import DT_S, WINDOW, RepeatResult, aggregate

SCHEMA = 2                     # 2 (2026-09-06): + cyc, per-occurrence DWT cycles
UART_DT_WARN_PCT = 0.1
ENERGY_COLUMNS = ["schema", "repeat", "phase", "n", "t_us", "e_uJ", "i_uA",
                  "e_step_uJ", "uart_dt_pct", "cyc"]


def _fmt(x: float) -> float | str:
    return "" if isinstance(x, float) and math.isnan(x) else x


def _rows_for(r: RepeatResult, label) -> list[dict]:
    rows = [{
        "schema": SCHEMA, "repeat": label, "phase": WINDOW, "n": r.windows,
        "t_us": r.t_window_us, "e_uJ": r.e_window_uJ, "i_uA": r.i_mean_uA,
        "e_step_uJ": r.e_step_uJ, "uart_dt_pct": _fmt(r.uart_dt_pct),
        "cyc": _fmt(r.cyc.get(WINDOW, float("nan")))}]
    for name, p in r.phases.items():
        rows.append({
            "schema": SCHEMA, "repeat": label, "phase": name, "n": p.n,
            "t_us": _fmt(p.t_us), "e_uJ": _fmt(p.e_uJ), "i_uA": _fmt(p.i_uA),
            "e_step_uJ": _fmt(p.e_uJ), "uart_dt_pct": "",
            "cyc": _fmt(r.cyc.get(name, float("nan")))})
    return rows


def energy_rows(results: list[RepeatResult]) -> list[dict]:
    rows = []
    for r in results:
        rows += _rows_for(r, r.repeat)
    if results:
        rows += _rows_for(aggregate(results), "agg")
    return rows


def write_energy_csv(path: pathlib.Path, results: list[RepeatResult]) -> None:
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=ENERGY_COLUMNS)
        w.writeheader()
        w.writerows(energy_rows(results))


def _typed(v: str):
    if v == "":
        return ""
    for cast in (int, float):
        try:
            return cast(v)
        except ValueError:
            pass
    return v


def read_energy_csv(path: pathlib.Path) -> list[dict]:
    with path.open(newline="") as fh:
        return [{k: _typed(v) for k, v in row.items()} for row in csv.DictReader(fh)]


def uart_warnings(results: list[RepeatResult]) -> list[str]:
    return [f"repeat {r.repeat}: marker window deviates {r.uart_dt_pct:+.3f} % "
            f"from UART (threshold {UART_DT_WARN_PCT} %)"
            for r in results
            if not math.isnan(r.uart_dt_pct) and abs(r.uart_dt_pct) > UART_DT_WARN_PCT]


def write_uart_csv(path: pathlib.Path, lines: list[tuple[str, str, str]]) -> None:
    """Every UART line of the job: (phase, receive time, line). phase is the
    repeat number, or banner / warmup / tail for what arrived outside a repeat."""
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["repeat", "t", "line"])
        w.writerows(lines)


def write_trace(path: pathlib.Path, cur: np.ndarray, bits: np.ndarray) -> None:
    np.savez_compressed(path, current_uA=cur.astype(np.float32),
                        bits=bits.astype(np.uint8), dt_s=np.float64(DT_S))


def write_meta(path: pathlib.Path, meta: dict) -> None:
    clean = {k: v for k, v in meta.items() if v is not None}
    path.write_text(tomli_w.dumps(clean))
