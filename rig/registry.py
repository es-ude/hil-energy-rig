"""Rig registry: which node is wired how. Single source of truth (spec §3)."""
from __future__ import annotations

import dataclasses
import pathlib
import tomllib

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
    logic_map: dict[str, str]
    notes: str = ""
    backend: str = "ppk2"
    selftest_e_step_uJ: tuple[float, float] | None = None
    selftest_spread_pct: float | None = None   # per-rig E_step spread limit; default in selftest.py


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


def _entry(rig_id: str, raw: dict) -> RigEntry:
    for key in ("dut", "probe_serial", "ppk2_serial", "wiring"):
        if key not in raw:
            raise RegistryError(f"[{rig_id}] missing {key}")
    backend = raw.get("backend", "ppk2")
    if backend not in BACKENDS:
        raise RegistryError(f"[{rig_id}] backend must be one of {BACKENDS}")
    band = raw.get("selftest_e_step_uJ")
    if band is not None:
        if len(band) != 2:
            raise RegistryError(f"[{rig_id}] selftest_e_step_uJ needs [lo, hi]")
        band = (float(band[0]), float(band[1]))
    spread = raw.get("selftest_spread_pct")
    if spread is not None:
        spread = float(spread)
        if spread <= 0:
            raise RegistryError(f"[{rig_id}] selftest_spread_pct must be > 0")
    return RigEntry(
        rig_id=rig_id,
        dut=str(raw["dut"]),
        probe_serial=str(raw["probe_serial"]),
        ppk2_serial=str(raw["ppk2_serial"]),
        wiring=int(raw["wiring"]),
        logic_map={str(k): str(v) for k, v in raw.get("logic_map", {}).items()},
        notes=str(raw.get("notes", "")),
        backend=backend,
        selftest_e_step_uJ=band,
        selftest_spread_pct=spread,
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
