"""Result files the core writes into <job>/results/ (spec §8)."""
from __future__ import annotations

import csv
import datetime as dt
import os
import pathlib

import tomli_w

from .uart import UartLine, clean

UART_COLUMNS = ("phase", "t", "line", "event")


def iso_ms(t_wall: float) -> str:
    """Wall clock (time.time()) as local ISO 8601 with milliseconds."""
    return dt.datetime.fromtimestamp(t_wall).isoformat(timespec="milliseconds")


class UartCsv:
    """uart.csv, streamed: one row per UART line as it arrives -- phase
    (preflash/pre/measure/post), receive time, line, control event or '' --
    so a killed job still leaves what the DUT said. rig-run flushes once per
    poll, not per line."""

    def __init__(self, path: pathlib.Path):
        self.path = pathlib.Path(path)
        self._fh = self.path.open("w", newline="")
        self._w = csv.writer(self._fh)
        self._w.writerow(UART_COLUMNS)
        self._fh.flush()

    def write(self, phase: str, line: UartLine, event: str = "") -> None:
        if self._fh is None:
            raise ValueError("uart.csv is closed")
        # clean(): a NUL from a power-on glitch would break every csv reader
        self._w.writerow([phase, iso_ms(line.t_wall), clean(line.text), event])

    def flush(self) -> None:
        if self._fh is not None:
            self._fh.flush()

    def close(self) -> None:
        """Flush and close; idempotent."""
        if self._fh is None:
            return
        fh, self._fh = self._fh, None
        fh.close()


def _drop_none(v):
    if isinstance(v, dict):
        return {k: _drop_none(x) for k, x in v.items() if x is not None}
    if isinstance(v, list):
        return [_drop_none(x) for x in v if x is not None]
    return v


def write_meta(path: pathlib.Path, meta: dict) -> None:
    """meta.toml atomically (temp file + os.replace): rigd, rigctl check or a
    kill mid-write see the previous or the new file, never half of one.
    None values are dropped at every level (TOML has no null)."""
    path = pathlib.Path(path)
    text = tomli_w.dumps(_drop_none(meta))          # TypeError before any file is touched
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with tmp.open("w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# meta key <- column of channels.csv's total row (spec §8.1: meta mirrors them)
TOTAL_META = (("energy_uJ", "e_high_total_uJ"), ("i_mean_uA", "i_high_uA"))


def apply_total_row(meta: dict, total: dict) -> None:
    """energy_uJ / i_mean_uA in meta from the total row; an empty cell drops
    the key, so a re-analysis never leaves a stale value behind."""
    for key, col in TOTAL_META:
        value = total.get(col)
        if value is None or value == "":
            meta.pop(key, None)
        else:
            meta[key] = float(value)
