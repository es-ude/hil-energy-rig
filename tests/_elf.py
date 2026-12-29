"""Minimal valid ELF files for tests that hand the rig a firmware image."""
from __future__ import annotations

import pathlib
import struct

_MACHINE = {"arm": 40, "riscv": 243}


def elf_header(arch: str = "arm") -> bytes:
    """A bare ELF32 little-endian executable header, no program or section tables."""
    ident = b"\x7fELF\x01\x01\x01" + bytes(9)
    return struct.pack("<16sHHIIIIIHHHHHH", ident, 2, _MACHINE[arch], 1,
                       0, 0, 0, 0, 52, 0, 0, 0, 0, 0)


def write_elf(path: pathlib.Path, arch: str = "arm", tail: bytes = b"") -> pathlib.Path:
    """`tail` makes files of the same arch distinguishable by content."""
    path.write_bytes(elf_header(arch) + tail)
    return path
