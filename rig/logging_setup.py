"""Uniform logging: console + timestamped file under logs/."""
from __future__ import annotations

import datetime as _dt
import logging
import pathlib

LOG_DIR = pathlib.Path(__file__).resolve().parent.parent / "logs"


def stamp() -> str:
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def file_logger(name: str, path: pathlib.Path) -> logging.Logger:
    """Console + exactly one log file at `path` (rig-run/rigd: the log belongs
    to the job or the service respectively, not in logs/)."""
    path.parent.mkdir(parents=True, exist_ok=True)

    log = logging.getLogger(name)
    log.setLevel(logging.INFO)
    log.propagate = False               # otherwise doubled as soon as rigd populates the root
    for h in log.handlers:              # otherwise every job leaks a FileHandler
        h.close()
    log.handlers.clear()

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s",
                            datefmt="%H:%M:%S")
    for h in (logging.StreamHandler(), logging.FileHandler(path)):
        h.setFormatter(fmt)
        log.addHandler(h)
    return log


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

    log.info("Log file: %s", path)
    return log, path
