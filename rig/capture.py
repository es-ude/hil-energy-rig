"""A finished capture on disk: what every profile reads (spec §4.1).
Repeats are loaded one at a time, so a profile holds one repeat's samples."""
from __future__ import annotations

import csv
import dataclasses
import pathlib
from collections.abc import Iterator

import numpy as np

from .manifest import Manifest, load_manifest
from .uart import FirmwareSpec, parse_banner


class CaptureError(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class Repeat:
    index: int
    current_uA: np.ndarray
    bits: np.ndarray
    uart_lines: list[str]


def read_uart_lines(path: pathlib.Path) -> dict[str, list[str]]:
    """uart.csv -> lines per label (repeat number, banner, warmup, tail), in file
    order. A short or long row gives None or a list where a string belongs
    (DictReader); such rows and empty lines are skipped, never a crash."""
    out: dict[str, list[str]] = {}
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            line, label = row.get("line"), row.get("repeat")
            if isinstance(line, str) and isinstance(label, str) and line.strip():
                out.setdefault(label, []).append(line)
    return out


@dataclasses.dataclass(frozen=True)
class Capture:
    spec: FirmwareSpec
    manifest: Manifest
    res_dir: pathlib.Path
    n_repeats: int

    def repeats(self) -> Iterator[Repeat]:
        uart = read_uart_lines(self.res_dir / "uart.csv")
        for i in range(self.n_repeats):
            with np.load(self.res_dir / f"trace_{i}.npz") as z:
                cur, bits = z["current_uA"].astype(float), z["bits"]
            yield Repeat(i, cur, bits, uart.get(str(i), []))


def load_capture(job_dir: pathlib.Path) -> Capture:
    """Rebuild the Capture of a finished job (rig-analyze)."""
    res = job_dir / "results"
    manifest = load_manifest(job_dir)
    try:
        banner = read_uart_lines(res / "uart.csv").get("banner", [])
    except OSError as e:
        raise CaptureError(f"uart.csv not readable: {e}") from None
    spec = parse_banner(banner)
    missing = [f"trace_{i}.npz" for i in range(manifest.repeats)
               if not (res / f"trace_{i}.npz").is_file()]
    if missing:
        raise CaptureError(f"traces gone (retention?): {', '.join(missing)}")
    return Capture(spec, manifest, res, manifest.repeats)
