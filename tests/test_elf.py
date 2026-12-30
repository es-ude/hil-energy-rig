import pytest

from rig.elf import ElfError, elf_arch, require_arch
from rig.targets import TARGETS
from tests._elf import elf_header, write_elf


def test_arch_follows_the_header(tmp_path):
    assert elf_arch(write_elf(tmp_path / "a.elf")) == "arm"
    assert elf_arch(write_elf(tmp_path / "r.elf", "riscv")) == "riscv"


@pytest.mark.parametrize("content", [b"\x7fELF", b"", b"MZ" + bytes(60)])
def test_not_an_elf(tmp_path, content):
    path = tmp_path / "x.elf"
    path.write_bytes(content)
    with pytest.raises(ElfError, match="not an ELF"):
        elf_arch(path)


@pytest.mark.parametrize("offset, patch, message", [
    (4, b"\x02", "64-bit"),
    (5, b"\x02", "big-endian"),
    (18, (62).to_bytes(2, "little"), "e_machine 62"),
])
def test_unsupported_header(tmp_path, offset, patch, message):
    header = bytearray(elf_header())
    header[offset:offset + len(patch)] = patch
    path = tmp_path / "x.elf"
    path.write_bytes(header)
    with pytest.raises(ElfError, match=message):
        elf_arch(path)


def test_require_arch(tmp_path):
    riscv = write_elf(tmp_path / "r.elf", "riscv")
    with pytest.raises(ElfError) as exc:
        require_arch(riscv, TARGETS["rp2040"])
    assert str(exc.value) == "elf is riscv, rp2040 runs arm only"
    assert require_arch(riscv, TARGETS["rp2350"]) == "riscv"
