"""A finished job's results/ as rig-run leaves it (spec §8), built from the
synthetic selftest span: for the rigctl check / selftest / rig-analyze tests."""
from __future__ import annotations

import functools
import pathlib

import numpy as np

from rig.channels import analyze_trace, write_channels_csv
from rig.results import UartCsv, write_meta
from rig.signals import N_SIGNALS, signal_name
from rig.synth import build_selftest_span
from rig.trace import TraceWriter
from rig.uart import UartLine

ALL = frozenset(range(N_SIGNALS))
EVENTS = (("pre", "!rig,start", "start"), ("measure", "!rig,end", "end"))


@functools.cache
def span() -> tuple[np.ndarray, np.ndarray]:
    return build_selftest_span()


@functools.cache
def _span_rows(driven: frozenset[int]) -> tuple[dict, ...]:
    # The default span is analysed once per driven set: keeps the suite fast.
    return tuple(analyze_trace(*span(), driven))


def write_result(res: pathlib.Path, *, driven: frozenset[int] = ALL, meta: dict | None = None,
                 events=EVENTS, cur: np.ndarray | None = None,
                 bits: np.ndarray | None = None) -> dict:
    """Trace files, channels.csv, uart.csv and meta.toml; `meta` overrides keys."""
    default = cur is None
    if default:
        cur, bits = span()
    cur, bits = np.asarray(cur, dtype=np.float32), np.asarray(bits, dtype=np.uint8)
    res.mkdir(parents=True, exist_ok=True)
    tw = TraceWriter(res)
    tw.append(cur, bits)
    tw.close()
    rows = (list(_span_rows(frozenset(driven))) if default
            else analyze_trace(cur, bits, frozenset(driven)))
    write_channels_csv(res / "channels.csv", rows)
    total = next(r for r in rows if r["signal"] == "total")
    m = {"start_mode": "uart", "end_reason": "end", "job_status": "ok",
         "duration_s": len(cur) * 1e-5, "max_duration_s": 10, "timeout_s": 60,
         "stream_gap_ms": 0.4, "energy_uJ": float(total["e_high_total_uJ"]),
         "i_mean_uA": float(total["i_high_uA"]), "events_total": len(events),
         "signals": {signal_name(n): {"ppk2": f"D{n}", "gpio": f"GP{2 + n}",
                                      "driven": n in driven} for n in range(N_SIGNALS)}}
    m.update(meta or {})
    write_meta(res / "meta.toml", m)
    u = UartCsv(res / "uart.csv")
    for i, (phase, line, event) in enumerate(events):
        u.write(phase, UartLine(line, float(i), 1.79e9 + i), event)
    u.close()
    return m
