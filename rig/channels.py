"""channels.csv: the same statistics for every logic channel D0..D7 (spec §3.4).
Names are labels; nothing here knows what a channel means."""
from __future__ import annotations

import csv
import pathlib
import statistics

import numpy as np

from .signals import DT_S, channel, edges, energy_uJ, high_intervals

SCHEMA = 1
N_CHANNELS = 8
COLUMNS = ["schema", "repeat", "ch", "name", "edges", "n_high", "t_high_us",
           "t_high_total_us", "e_high_uJ", "e_high_total_uJ", "i_high_uA",
           "duty_pct", "t_first_rise_us"]
_COUNTS = ("edges", "n_high")
_VALUES = ("t_high_us", "t_high_total_us", "e_high_uJ", "e_high_total_uJ",
           "i_high_uA", "duty_pct", "t_first_rise_us")


def _row(repeat, ch: str, name: str, **vals) -> dict:
    r = {c: "" for c in COLUMNS}
    r.update(schema=SCHEMA, repeat=repeat, ch=ch, name=name, **vals)
    return r


def channel_rows(cur: np.ndarray, bits: np.ndarray, names: dict[int, str],
                 repeat: int) -> list[dict]:
    rows = []
    for n in range(N_CHANNELS):
        ch = channel(bits, n)
        rise, fall = edges(ch)
        iv = high_intervals(ch)
        vals: dict = {"edges": int(len(rise) + len(fall)), "n_high": len(iv),
                      "duty_pct": 100.0 * float(ch.mean()) if len(ch) else ""}
        if len(rise):
            vals["t_first_rise_us"] = float(rise[0]) * DT_S * 1e6
        if iv:
            t = [(b - a) * DT_S * 1e6 for a, b in iv]
            e = [energy_uJ(cur[a:b]) for a, b in iv]
            vals.update(t_high_us=float(statistics.median(t)), t_high_total_us=float(sum(t)),
                        e_high_uJ=float(statistics.median(e)), e_high_total_uJ=float(sum(e)),
                        i_high_uA=float(np.concatenate([cur[a:b] for a, b in iv]).mean()))
        rows.append(_row(repeat, f"D{n}", names.get(n, ""), **vals))
    rows.append(_row(repeat, "total", "", e_high_total_uJ=energy_uJ(cur),
                     i_high_uA=float(cur.mean()) if len(cur) else "",
                     t_high_total_us=len(cur) * DT_S * 1e6))
    return rows


def aggregate_rows(rows: list[dict]) -> list[dict]:
    """Median over repeats per channel; counts as int(median); empty cells skipped."""
    out = []
    for ch in [f"D{n}" for n in range(N_CHANNELS)] + ["total"]:
        rr = [r for r in rows if r["ch"] == ch and r["repeat"] != "agg"]
        if not rr:
            continue
        agg = _row("agg", ch, rr[0]["name"])
        for k in _COUNTS + _VALUES:
            xs = [float(r[k]) for r in rr if r[k] != ""]
            if xs:
                m = statistics.median(xs)
                agg[k] = int(m) if k in _COUNTS else float(m)
        out.append(agg)
    return out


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
