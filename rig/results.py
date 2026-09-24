"""Result files the core writes into <job>/results/ (spec §3)."""
from __future__ import annotations

import csv
import pathlib

import numpy as np
import tomli_w

from .signals import DT_S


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
