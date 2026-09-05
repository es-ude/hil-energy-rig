"""The rig_selftest firmware as canonical reference job (spec §8.3)."""
from __future__ import annotations

import pathlib
import shutil
import statistics
import subprocess

import tomli_w

from .registry import RigEntry

EXPECTED_T_US = {"forward": 2000.0, "backward": 2500.0, "optim": 500.0}
STEPS_PER_WINDOW = 10
T_TOL_PCT = 1.0
SPREAD_TOL_PCT = 0.5


def check_selftest(rows: list[dict], entry: RigEntry) -> list[str]:
    problems: list[str] = []
    reps = [r for r in rows if r["repeat"] != "agg"]
    for phase, exp in EXPECTED_T_US.items():
        ts = [float(r["t_us"]) for r in reps if r["phase"] == phase and r["t_us"] != ""]
        if not ts:
            problems.append(f"{phase}: no phase intervals measured")
            continue
        med = statistics.median(ts)
        if abs(med - exp) > exp * T_TOL_PCT / 100:
            problems.append(f"{phase}: {med:.1f} us, expected {exp:.0f} us (+-{T_TOL_PCT} %)")
    e = [float(r["e_step_uJ"]) for r in reps if r["phase"] == "window"]
    if len(e) < 2:
        problems.append("fewer than 2 repeats")
        return problems
    med = statistics.median(e)
    spread = 100.0 * statistics.pstdev(e) / med if med else float("inf")
    if spread > SPREAD_TOL_PCT:
        problems.append(f"E_step spread {spread:.3f} % over {len(e)} repeats "
                        f"(limit {SPREAD_TOL_PCT} %)")
    if entry.selftest_e_step_uJ:
        lo, hi = entry.selftest_e_step_uJ
        if not lo <= med <= hi:
            problems.append(f"E_step {med:.2f} uJ outside band [{lo}, {hi}] uJ")
    return problems


def _git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def write_selftest_bundle(dest: pathlib.Path, elf: pathlib.Path, entry: RigEntry,
                          repeats: int = 10) -> pathlib.Path:
    dest.mkdir(parents=True)
    shutil.copy2(elf, dest / "rig_selftest.elf")
    manifest = {
        "firmware": {"elf": "rig_selftest.elf", "git_sha": _git_sha(),
                     "config_id": "rig_selftest"},
        "rig": {"dut": entry.dut, "rig_id": entry.rig_id},
        "measurement": {"n_steps": STEPS_PER_WINDOW, "repeats": repeats,
                        "timeout_s": 300, "seconds_per_repeat": 3.0},
    }
    (dest / "manifest.toml").write_text(tomli_w.dumps(manifest))
    return dest
