"""The per-dut flash facts, one row per supported target.

A module of its own, importing nothing from `rig`: registry, manifest and flash all
need these rows, and keeping them in flash would close the cycle
registry -> flash -> backends -> registry.
"""
from __future__ import annotations

import dataclasses

DEFAULT_INTERFACE = "interface/cmsis-dap.cfg"
DETECT_ORDER = ("rp2350", "rp2040")


@dataclasses.dataclass(frozen=True)
class Target:
    dut: str
    cfg: str                      # openocd target config
    arches: tuple[str, ...]       # ELF architectures the chip runs; empty = unknown
    cores: tuple[str, ...]        # core names in openocd's examine line
    khz: int | None               # None: the target cfg manages the adapter speed
    before: tuple[str, ...]       # extra -c commands ahead of the target cfg
    after: tuple[str, ...]        # extra -c commands following it
    recipe: str                   # "plain" or "rp2350"
    core_required: bool           # detect fails when openocd names no core


def _stm32(dut: str, core: str) -> Target:
    # Replaces the stock handler, whose DBGMCU bits keep the clocks running in low power
    # and so would skew the energy measurement.
    examine_end = (f"{dut}.cpu configure -event examine-end "
                   "{ mmw 0xE0042004 0 0x7; mmw 0xE0042008 0x1800 0 }")
    return Target(dut, f"target/{dut}.cfg", ("arm",), (core,), None,
                  (), (examine_end,), "plain", True)


TARGETS: dict[str, Target] = {t.dut: t for t in (
    Target("rp2040", "target/rp2040.cfg", ("arm",), ("Cortex-M0+",), 5000,
           (), (), "plain", False),
    Target("rp2350", "target/rp2350.cfg", ("arm", "riscv"), ("Cortex-M33",), 5000,
           ("set USE_CORE {cm0 cm1 rv0 rv1}",), (), "rp2350", False),
    _stm32("stm32f4x", "Cortex-M4"),
    _stm32("stm32f7x", "Cortex-M7"),
)}

_CORE_OWNERS = {core: t.dut for t in TARGETS.values() for core in t.cores}


def resolve_target(name: str) -> Target:
    """The table row, or for any other openocd target name the plain recipe."""
    if name in TARGETS:
        return TARGETS[name]
    return Target(name, f"target/{name}.cfg", (), (), 5000, (), (), "plain", False)


def core_owner(core: str) -> str | None:
    return _CORE_OWNERS.get(core)
