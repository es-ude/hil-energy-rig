"""Einheitliches Logging: Konsole + Zeitstempel-Datei unter logs/."""
from __future__ import annotations

import datetime as _dt
import logging
import pathlib

LOG_DIR = pathlib.Path(__file__).resolve().parent.parent / "logs"


def stamp() -> str:
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def setup(name: str, level: int = logging.INFO) -> tuple[logging.Logger, pathlib.Path]:
    LOG_DIR.mkdir(exist_ok=True)
    path = LOG_DIR / f"{stamp()}_{name}.log"

    log = logging.getLogger(name)
    log.setLevel(level)
    log.handlers.clear()

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s",
                            datefmt="%H:%M:%S")
    for h in (logging.StreamHandler(), logging.FileHandler(path)):
        h.setFormatter(fmt)
        log.addHandler(h)

    log.info("Logdatei: %s", path)
    return log, path
