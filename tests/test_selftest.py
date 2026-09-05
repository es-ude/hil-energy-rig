import pytest

from rig.registry import RigEntry
from rig.results import read_energy_csv
from rig.selftest import check_selftest, write_selftest_bundle

ENTRY = RigEntry("rig-a", "rp2350", "P", "K", 1, {})
BAND = RigEntry("rig-a", "rp2350", "P", "K", 1, {}, selftest_e_step_uJ=(100.0, 200.0))


def rows(t_fwd=2000.0, e_steps=(150.0, 150.05, 149.95)):
    out = []
    for i, e in enumerate(e_steps):
        out.append({"repeat": i, "phase": "window", "n": 3, "t_us": 50000.0, "e_step_uJ": e})
        out.append({"repeat": i, "phase": "forward", "n": 10, "t_us": t_fwd, "e_step_uJ": 60.0})
        out.append({"repeat": i, "phase": "backward", "n": 10, "t_us": 2500.0, "e_step_uJ": 70.0})
        out.append({"repeat": i, "phase": "optim", "n": 10, "t_us": 500.0, "e_step_uJ": 20.0})
    return out


def test_pass():
    assert check_selftest(rows(), ENTRY) == []
    assert check_selftest(rows(), BAND) == []


def test_phase_duration_out_of_band():
    problems = check_selftest(rows(t_fwd=2100.0), ENTRY)
    assert any("forward" in p and "2100" in p for p in problems)


def test_spread_too_large():
    problems = check_selftest(rows(e_steps=(150.0, 160.0, 140.0)), ENTRY)
    assert any("spread" in p for p in problems)


def test_absolute_band():
    problems = check_selftest(rows(e_steps=(250.0, 250.0, 250.0)), BAND)
    assert any("band" in p for p in problems)


def test_missing_phase_is_reported():
    r = [x for x in rows() if x["phase"] != "optim"]
    assert any("optim" in p for p in check_selftest(r, ENTRY))


def test_write_bundle(tmp_path):
    elf = tmp_path / "rig_selftest.elf"
    elf.write_bytes(b"\x7fELF")
    dest = tmp_path / "staging" / "leo" / "selftest-x"
    b = write_selftest_bundle(dest, elf, ENTRY, repeats=3)
    text = (b / "manifest.toml").read_text()
    assert 'rig_id = "rig-a"' in text and "repeats = 3" in text and "n_steps = 10" in text
    assert (b / "rig_selftest.elf").read_bytes() == b"\x7fELF"
