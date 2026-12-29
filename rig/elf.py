"""Which architecture a firmware ELF was built for, read from its header."""
from __future__ import annotations

import pathlib

from .targets import Target

_MACHINES = {40: "arm", 243: "riscv"}


class ElfError(ValueError):
    pass


def elf_arch(path: pathlib.Path) -> str:
    """"arm" or "riscv"; ElfError for anything the rig's targets cannot run."""
    with path.open("rb") as f:
        head = f.read(20)
    if len(head) < 20 or head[:4] != b"\x7fELF":
        raise ElfError(f"{path.name} is not an ELF file")
    if head[4] != 1:
        raise ElfError(f"{path.name} is a 64-bit ELF, the targets are 32-bit")
    if head[5] != 1:
        raise ElfError(f"{path.name} is a big-endian ELF, the targets are little-endian")
    machine = int.from_bytes(head[18:20], "little")
    if machine not in _MACHINES:
        raise ElfError(f"{path.name} has e_machine {machine}, neither Arm nor RISC-V")
    return _MACHINES[machine]


def require_arch(path: pathlib.Path, target: Target) -> str:
    """The ELF's arch, if `target` runs it. Only for table targets: a free-form
    target lists no arches, so its caller skips the check."""
    arch = elf_arch(path)
    if arch not in target.arches:
        raise ElfError(f"elf is {arch}, {target.dut} runs {' or '.join(target.arches)} only")
    return arch
