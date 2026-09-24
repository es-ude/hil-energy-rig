import os
import stat

from rig.manifest import parse_manifest, validate_bundle
from rig.registry import Registry, RigEntry
from rig.selftest import check_selftest, selftest_timeout_s, write_selftest_bundle

ENTRY = RigEntry("rig-a", "rp2350", "P", "K", 1, {})
BAND = RigEntry("rig-a", "rp2350", "P", "K", 1, {}, selftest_e_step_uJ=(100.0, 200.0))
LOOSE = RigEntry("rig-a", "rp2040", "P", "K", 1, {}, selftest_spread_pct=0.5)
REGISTRY = Registry({"rig-a": ENTRY})


def rows(t_fwd=2000.0, e_steps=(150.0, 150.05, 149.95), n_fwd=10):
    out = []
    for i, e in enumerate(e_steps):
        out.append({"repeat": i, "phase": "window", "n": 3, "t_us": 50000.0, "e_step_uJ": e})
        out.append({"repeat": i, "phase": "forward", "n": n_fwd, "t_us": t_fwd, "e_step_uJ": 60.0})
        out.append({"repeat": i, "phase": "backward", "n": 10, "t_us": 2500.0, "e_step_uJ": 70.0})
        out.append({"repeat": i, "phase": "optim", "n": 10, "t_us": 500.0, "e_step_uJ": 20.0})
    return out


def ch_rows(frames=30, widths=(1000.0, 2000.0, 3000.0, 4000.0), rise=(5.0, 5.0, 5.0, 5.0), n=None):
    out = []
    for rep in range(3):
        for c in range(8):
            per = 10 if c in (1, 2, 3) else 1
            r = {"repeat": rep, "ch": f"D{c}", "n_high": (n or {}).get(c, frames * per),
                 "t_high_us": "", "t_first_rise_us": ""}
            if c >= 4:
                r["t_high_us"] = widths[c - 4]
                r["t_first_rise_us"] = rise[c - 4]
            out.append(r)
    return out


def test_pass():
    assert check_selftest(rows(), ENTRY, ch_rows()) == []
    assert check_selftest(rows(), BAND, ch_rows()) == []


def test_phase_duration_out_of_band():
    problems = check_selftest(rows(t_fwd=2100.0), ENTRY, ch_rows())
    assert any("forward" in p and "2100" in p for p in problems)


def test_spread_too_large():
    problems = check_selftest(rows(e_steps=(150.0, 160.0, 140.0)), ENTRY, ch_rows())
    assert any("spread" in p for p in problems)


def test_absolute_band():
    problems = check_selftest(rows(e_steps=(250.0, 250.0, 250.0)), BAND, ch_rows())
    assert any("band" in p for p in problems)


def test_step_count_out_of_band():
    problems = check_selftest(rows(n_fwd=5), ENTRY, ch_rows())
    assert any("forward: 5 intervals per window, expected 10" in p for p in problems)


def test_missing_phase_is_reported():
    r = [x for x in rows() if x["phase"] != "optim"]
    assert any("optim" in p for p in check_selftest(r, ENTRY, ch_rows()))


def _bundle(tmp_path, repeats=3):
    elf = tmp_path / "rig_selftest.elf"
    elf.write_bytes(b"\x7fELF")
    (tmp_path / "staging").mkdir()
    dest = tmp_path / "staging" / "leo" / "selftest-x"
    return write_selftest_bundle(dest, elf, ENTRY, repeats=repeats)


def test_write_bundle(tmp_path):
    b = _bundle(tmp_path)
    text = (b / "manifest.toml").read_text()
    assert 'rig_id = "rig-a"' in text and "repeats = 3" in text and "n_steps = 10" in text
    assert (b / "rig_selftest.elf").read_bytes() == b"\x7fELF"
    m = validate_bundle(b, REGISTRY)         # the daemon must accept what we write
    assert m.rig_id == "rig-a" and m.repeats == 3


def test_bundle_timeout_survives_many_repeats(tmp_path):
    b = _bundle(tmp_path, repeats=100)
    m = parse_manifest((b / "manifest.toml").read_text())
    assert m.repeats == 100 and m.timeout_s >= 720
    assert selftest_timeout_s(100_000) <= 4 * 3600


def test_staging_user_dir_is_private(tmp_path):
    old = os.umask(0o022)
    try:
        _bundle(tmp_path)
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(tmp_path / "staging" / "leo").st_mode) == 0o700


def test_spread_limit_is_tight():
    """A real run spreads 0.03-0.05 %; 0.2 % must already fail."""
    e = tuple(150.0 * (1 + 0.004 * (i % 2)) for i in range(10))   # pstdev/median = 0.2 %
    assert any("spread" in p for p in check_selftest(rows(e_steps=e), ENTRY, ch_rows()))
    assert check_selftest(rows(), ENTRY, ch_rows()) == []


def test_spread_limit_per_rig():
    """The Pico (RP2040) spreads 0.18-0.20 % by itself (2026-09-15, four runs);
    its registry entry widens the limit, the default stays tight."""
    e = tuple(150.0 * (1 + 0.004 * (i % 2)) for i in range(10))          # 0.2 %
    assert check_selftest(rows(e_steps=e), LOOSE, ch_rows()) == []
    e2 = tuple(150.0 * (1 + 0.012 * (i % 2)) for i in range(10))         # 0.6 %
    assert any("spread" in p and "0.5" in p for p in check_selftest(rows(e_steps=e2), LOOSE, ch_rows()))


def test_channels_pass():
    assert check_selftest(rows(), ENTRY, ch_rows()) == []


def test_swapped_d5_d6_fails():
    probs = check_selftest(rows(), ENTRY, ch_rows(widths=(1000.0, 3000.0, 2000.0, 4000.0)))
    assert any("D5" in p for p in probs) and any("D6" in p for p in probs)


def test_dead_channel_fails():
    probs = check_selftest(rows(), ENTRY, ch_rows(n={7: 0}))
    assert any("D7" in p for p in probs)


def test_dead_phase_wire_fails():
    probs = check_selftest(rows(), ENTRY, ch_rows(n={2: 0}))
    assert any("D2" in p for p in probs)


def test_rises_not_together_fail():
    probs = check_selftest(rows(), ENTRY, ch_rows(rise=(5.0, 5.0, 25.0, 5.0)))
    assert any("common edge" in p for p in probs)


def test_clipped_frame_tolerated():
    assert check_selftest(rows(), ENTRY, ch_rows(n={1: 290, 4: 29})) == []


def test_too_few_frames():
    assert any("frames" in p for p in check_selftest(rows(), ENTRY, ch_rows(frames=2)))


def test_partial_windows_at_both_ends_are_tolerated():
    """Complete phase pulses inside the partial windows at both capture ends
    count, complete windows do not: up to two extra windows' worth (seen on
    rig-a 2026-09-15: 27 frames, 286 forward pulses)."""
    assert check_selftest(rows(), ENTRY, ch_rows(frames=27, n={1: 286, 2: 289, 3: 290, 4: 28})) == []
    assert any("D1" in p for p in check_selftest(rows(), ENTRY, ch_rows(frames=27, n={1: 291})))
    assert any("D1" in p for p in check_selftest(rows(), ENTRY, ch_rows(frames=27, n={1: 259})))
