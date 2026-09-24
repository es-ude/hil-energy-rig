"""The rig_selftest firmware as canonical reference job (spec §8.3)."""
from __future__ import annotations

import pathlib
import shutil
import statistics
import subprocess

import tomli_w

from .manifest import MAX_TIMEOUT_S
from .registry import RigEntry

EXPECTED_T_US = {"forward": 2000.0, "backward": 2500.0, "optim": 500.0}
STEPS_PER_WINDOW = 10
SECONDS_PER_REPEAT = 3.0
T_TOL_PCT = 1.0
# Default; the registry overrides it per rig (selftest_spread_pct). Observed
# 0.03-0.05 % on the Pico 2 (2026-09-06), 0.18-0.20 % on the Pico / RP2040
# (2026-09-15, random between repeats, no warm-up trend).
SPREAD_TOL_PCT = 0.1
# Per channel: pulses per frame and median pulse width in us (None: checked
# via energy.csv above). Every channel has its own signature (spec §6.1), so a
# swapped or dead wire on any of D0..D7 fails.
EXPECTED_CHANNELS = {0: (1, None), 1: (STEPS_PER_WINDOW, None), 2: (STEPS_PER_WINDOW, None),
                     3: (STEPS_PER_WINDOW, None), 4: (1, 1000.0), 5: (1, 2000.0),
                     6: (1, 3000.0), 7: (1, 4000.0)}
WIDTH_TOL_PCT = 1.0
WIDTH_TOL_MIN_US = 20.0       # two samples at 100 kHz
MIN_FRAMES = 3
COMMON_EDGE_US = 10.0         # one sample: D4..D7 rise in one register write


def check_selftest(rows: list[dict], entry: RigEntry,
                   channel_rows: list[dict]) -> list[str]:
    problems: list[str] = check_channels(channel_rows)
    reps = [r for r in rows if r["repeat"] != "agg"]
    for phase, exp in EXPECTED_T_US.items():
        ts = [float(r["t_us"]) for r in reps if r["phase"] == phase and r["t_us"] != ""]
        if not ts:
            problems.append(f"{phase}: no phase intervals measured")
            continue
        med = statistics.median(ts)
        if abs(med - exp) > exp * T_TOL_PCT / 100:
            problems.append(f"{phase}: {med:.1f} us, expected {exp:.0f} us (+-{T_TOL_PCT} %)")
        ns = [int(r["n"]) for r in reps if r["phase"] == phase and r["n"] != ""]
        n_med = int(statistics.median(ns)) if ns else 0
        if n_med != STEPS_PER_WINDOW:
            problems.append(f"{phase}: {n_med} intervals per window, "
                            f"expected {STEPS_PER_WINDOW}")
    e = [float(r["e_step_uJ"]) for r in reps if r["phase"] == "window"]
    if len(e) < 2:
        problems.append("fewer than 2 repeats")
        return problems
    med = statistics.median(e)
    spread = 100.0 * statistics.pstdev(e) / med if med else float("inf")
    tol = entry.selftest_spread_pct or SPREAD_TOL_PCT
    if spread > tol:
        problems.append(f"E_step spread {spread:.3f} % over {len(e)} repeats "
                        f"(limit {tol} %)")
    if entry.selftest_e_step_uJ:
        lo, hi = entry.selftest_e_step_uJ
        if not lo <= med <= hi:
            problems.append(f"E_step {med:.2f} uJ outside band [{lo}, {hi}] uJ")
    return problems


def _num(v) -> float | None:
    return None if v == "" or v is None else float(v)


def check_channels(channel_rows: list[dict]) -> list[str]:
    """channels.csv against the D0..D7 signatures: pulse counts per frame,
    D4..D7 widths, and D4..D7 rising in the same sample."""
    problems: list[str] = []
    reps = sorted({r["repeat"] for r in channel_rows if r["repeat"] != "agg"})
    if not reps:
        return ["channels.csv has no repeat rows"]
    widths: dict[int, list[float]] = {c: [] for c in EXPECTED_CHANNELS}
    for rep in reps:
        by_ch = {r["ch"]: r for r in channel_rows if r["repeat"] == rep}
        frames = int(_num(by_ch.get("D0", {}).get("n_high")) or 0)
        if frames < MIN_FRAMES:
            problems.append(f"repeat {rep}: {frames} complete frames on D0, need >= {MIN_FRAMES}")
            continue
        rises = []
        for c, (per, _) in EXPECTED_CHANNELS.items():
            row = by_ch.get(f"D{c}", {})
            n = int(_num(row.get("n_high")) or 0)
            # Complete pulses in the partial frames at both capture ends count,
            # complete frames do not (frames = complete D0 windows): up to two
            # extra frames' worth; one frame's signature may be clipped.
            if not (frames - 1) * per <= n <= (frames + 2) * per:
                problems.append(f"repeat {rep}: D{c}: {n} pulses, expected "
                                f"{(frames - 1) * per}..{(frames + 2) * per} -- wire swapped or dead?")
            t = _num(row.get("t_high_us"))
            if t is not None:
                widths[c].append(t)
            if c >= 4:
                rises.append(_num(row.get("t_first_rise_us")))
        if None not in rises and max(rises) - min(rises) > COMMON_EDGE_US:
            problems.append(f"repeat {rep}: D4..D7 have no common edge (first rises "
                            + ", ".join(f"{x:.0f}" for x in rises) + " us)")
    for c, (_, exp) in EXPECTED_CHANNELS.items():
        if exp is None or not widths[c]:
            continue
        t = statistics.median(widths[c])
        tol = max(exp * WIDTH_TOL_PCT / 100, WIDTH_TOL_MIN_US)
        if abs(t - exp) > tol:
            problems.append(f"D{c}: pulse {t:.0f} us, expected {exp:.0f} us (+-{tol:.0f} us) "
                            "-- wire swapped or dead?")
    return problems


def _git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def selftest_timeout_s(repeats: int) -> int:
    """Flash + settle overhead plus twice the nominal measuring time: the
    watchdog must outlive a healthy run at any --repeats, or the sentinel
    reports a broken rig when it only ran long."""
    return min(MAX_TIMEOUT_S, 120 + int(repeats * SECONDS_PER_REPEAT * 2))


def write_selftest_bundle(dest: pathlib.Path, elf: pathlib.Path, entry: RigEntry,
                          repeats: int = 10) -> pathlib.Path:
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)   # staging/<user> is 0700
    dest.mkdir()
    shutil.copy2(elf, dest / "rig_selftest.elf")
    manifest = {
        "firmware": {"elf": "rig_selftest.elf", "git_sha": _git_sha(),
                     "config_id": "rig_selftest"},
        "rig": {"dut": entry.dut, "rig_id": entry.rig_id},
        "measurement": {"n_steps": STEPS_PER_WINDOW, "repeats": repeats,
                        "timeout_s": selftest_timeout_s(repeats),
                        "seconds_per_repeat": SECONDS_PER_REPEAT},
    }
    (dest / "manifest.toml").write_text(tomli_w.dumps(manifest))
    return dest
