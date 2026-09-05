"""rigd.toml (spec §5). Shared by rigd and rigctl."""
from __future__ import annotations

import dataclasses
import os
import pathlib
import sys
import tomllib

DEFAULT_CONFIG = "/etc/odt-rig/rigd.toml"


class ConfigError(ValueError):
    pass


def _default_rig_run() -> list[str]:
    return [sys.executable, "-m", "rig.run"]


@dataclasses.dataclass(frozen=True)
class Config:
    spool: pathlib.Path
    registry: pathlib.Path
    log: pathlib.Path
    poll_s: float = 2.0
    health_retry_s: float = 180.0
    notify_hook: str | None = None
    fail_streak: int = 3
    rig_run: list[str] = dataclasses.field(default_factory=_default_rig_run)


def parse_config(text: str) -> Config:
    try:
        d = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"rigd.toml: {e}") from None
    for key in ("spool", "registry", "log"):
        if key not in d:
            raise ConfigError(f"rigd.toml: missing {key}")
    return Config(
        spool=pathlib.Path(d["spool"]),
        registry=pathlib.Path(d["registry"]),
        log=pathlib.Path(d["log"]),
        poll_s=float(d.get("poll_s", 2.0)),
        health_retry_s=float(d.get("health_retry_s", 180.0)),
        notify_hook=d.get("notify_hook"),
        fail_streak=int(d.get("fail_streak", 3)),
        rig_run=[str(x) for x in d["rig_run"]] if "rig_run" in d else _default_rig_run(),
    )


def load_config(path: pathlib.Path | None = None) -> Config:
    path = pathlib.Path(path or os.environ.get("RIG_CONFIG", DEFAULT_CONFIG))
    try:
        return parse_config(path.read_text())
    except FileNotFoundError:
        raise ConfigError(f"rigd.toml not found: {path} (set RIG_CONFIG)") from None
