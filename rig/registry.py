"""Rig registry: which node is wired how. Single source of truth (spec §3)."""
from __future__ import annotations

import dataclasses
import math
import pathlib
import tomllib

from .targets import DEFAULT_INTERFACE, TARGETS

BACKENDS = ("ppk2", "fake")


class RegistryError(ValueError):
    pass


@dataclasses.dataclass(frozen=True)
class RigEntry:
    rig_id: str
    dut: str
    probe_serial: str
    ppk2_serial: str
    wiring: int
    logic_map: dict[str, str]                  # physical keys d0..d7 -> GPn (spec §9)
    notes: str = ""
    backend: str = "ppk2"
    selftest_e_frame_uJ: tuple[float, float] | None = None   # signal 7 e_high band; selftest.py
    selftest_spread_pct: float | None = None   # per-rig spread limit across runs; default in selftest.py
    openocd_interface: str = DEFAULT_INTERFACE  # openocd config of the debug probe
    openocd_target: str | None = None          # None: the dut's cfg; replaces only the cfg path


@dataclasses.dataclass
class Registry:
    rigs: dict[str, RigEntry]

    def get(self, rig_id: str) -> RigEntry:
        try:
            return self.rigs[rig_id]
        except KeyError:
            raise RegistryError(
                f"unknown rig {rig_id!r}; known: {sorted(self.rigs)}") from None

    def duts(self) -> set[str]:
        return {r.dut for r in self.rigs.values()}

    def matching(self, dut: str) -> list[RigEntry]:
        return sorted((r for r in self.rigs.values() if r.dut == dut),
                      key=lambda r: r.rig_id)


def _finite(value) -> float | None:
    """float(value) if that is a finite number, else None (strings, NaN, inf)."""
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _frame_band(rig_id: str, raw: dict) -> tuple[float, float] | None:
    if "selftest_e_step_uJ" in raw:
        # Calibrated on the previous selftest firmware (energy per step); the
        # frame energy of signal 7 is a different quantity, nothing carries over.
        raise RegistryError(f"[{rig_id}] selftest_e_step_uJ was renamed selftest_e_frame_uJ; "
                            "recalibrate with rigctl selftest on the new firmware")
    band = raw.get("selftest_e_frame_uJ")
    if band is None:
        return None
    if not isinstance(band, list) or len(band) != 2:
        raise RegistryError(f"[{rig_id}] selftest_e_frame_uJ needs [lo, hi]")
    lo, hi = _finite(band[0]), _finite(band[1])
    if lo is None or hi is None:
        raise RegistryError(f"[{rig_id}] selftest_e_frame_uJ needs two finite numbers [lo, hi], "
                            f"got {band}")
    if lo > hi:
        raise RegistryError(f"[{rig_id}] selftest_e_frame_uJ needs lo <= hi, got [{lo}, {hi}]")
    return lo, hi


def _openocd_cfg(rig_id: str, raw: dict, key: str) -> str | None:
    if key not in raw:
        return None
    if not isinstance(raw[key], str) or not raw[key]:
        raise RegistryError(f"[{rig_id}] {key} must be a non-empty string, got {raw[key]!r}")
    return raw[key]


def _entry(rig_id: str, raw: dict) -> RigEntry:
    for key in ("dut", "probe_serial", "ppk2_serial", "wiring"):
        if key not in raw:
            raise RegistryError(f"[{rig_id}] missing {key}")
    dut = str(raw["dut"])
    if dut not in TARGETS:
        raise RegistryError(f"[{rig_id}] unknown dut {dut!r}; known: {', '.join(TARGETS)}")
    backend = raw.get("backend", "ppk2")
    if backend not in BACKENDS:
        raise RegistryError(f"[{rig_id}] backend must be one of {BACKENDS}")
    band = _frame_band(rig_id, raw)
    spread = raw.get("selftest_spread_pct")
    if spread is not None:
        value = _finite(spread)
        if value is None or value <= 0:
            # NaN would pass a plain `<= 0` and disable the spread check silently
            raise RegistryError(f"[{rig_id}] selftest_spread_pct must be a finite number > 0, "
                                f"got {spread!r}")
        spread = value
    return RigEntry(
        rig_id=rig_id,
        dut=dut,
        probe_serial=str(raw["probe_serial"]),
        ppk2_serial=str(raw["ppk2_serial"]),
        wiring=int(raw["wiring"]),
        logic_map={str(k): str(v) for k, v in raw.get("logic_map", {}).items()},
        notes=str(raw.get("notes", "")),
        backend=backend,
        selftest_e_frame_uJ=band,
        selftest_spread_pct=spread,
        openocd_interface=_openocd_cfg(rig_id, raw, "openocd_interface") or DEFAULT_INTERFACE,
        openocd_target=_openocd_cfg(rig_id, raw, "openocd_target"),
    )


def parse_registry(text: str) -> Registry:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise RegistryError(f"rigs.toml: {e}") from None
    rigs = {}
    for rig_id, raw in data.items():
        if not isinstance(raw, dict):
            raise RegistryError(f"[{rig_id}] must be a table")
        rigs[rig_id] = _entry(rig_id, raw)
    return Registry(rigs)


def load_registry(path: pathlib.Path) -> Registry:
    try:
        return parse_registry(path.read_text())
    except FileNotFoundError:
        raise RegistryError(f"rigs.toml not found: {path}") from None
