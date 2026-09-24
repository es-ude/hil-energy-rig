"""Profile none: the core's channels.csv is the whole result."""
from __future__ import annotations

import logging
import pathlib

from ..capture import Capture
from ..channels import read_channels_csv
from ..manifest import Manifest
from ..uart import FirmwareSpec

NAME = "none"


def validate(spec: FirmwareSpec, manifest: Manifest) -> None:
    pass


def trigger(spec: FirmwareSpec) -> int | None:
    return None


def analyze(cap: Capture, meta: dict, log: logging.Logger) -> list[str]:
    return []


def check(res_dir: pathlib.Path, meta: dict) -> list[str]:
    p = res_dir / "channels.csv"
    if not p.exists():
        return ["channels.csv missing"]
    if not any(r["repeat"] != "agg" for r in read_channels_csv(p)):
        return ["channels.csv has no repeat rows"]
    return []
