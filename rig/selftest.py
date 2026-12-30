"""The rig_selftest firmware as canonical reference job (spec §9).

The firmware drives all eight signals: rig_measure_start(), SYNC_GAP_MS, then
FRAMES frames of FRAME_MS in which all eight rise in one register write and
signal n falls after width_ms(n) = n+1 ms (signal 7 ends with the load);
SYNC_GAP_MS after the last fall rig_measure_end(). One job is judged from its
channels.csv and meta.toml; the frame energy of signal 7 across jobs.

Sync errors, signed ms, positive = the host's cut lies LATER than the
firmware's request. rig-run maps each control line to the start of its
transmission (tx_time_s, spec §6) and the firmware counts SYNC_GAP_MS from the
call, so no transmission term appears here:
    start: first rise at SYNC_GAP_MS - e_s  ->  e_s = SYNC_GAP_MS - t_first_rise
    end:   duration = t_last_fall + SYNC_GAP_MS + e_e
           ->  e_e = (duration - t_last_fall) - SYNC_GAP_MS
"""
from __future__ import annotations

import pathlib
import shutil
import statistics
import subprocess

import tomli_w

from .check import as_float, clamp_problems, stream_gap_problem
from .registry import RigEntry
from .signals import N_SIGNALS, signal_name
from .synth import FRAMES, SYNC_GAP_MS, width_ms

SELFTEST_ELF = "rig_selftest.elf"
SELFTEST_CONFIG_ID = "rig_selftest"       # the firmware's spec line echoes it
# The span is ~2 s (50 ms + 20 frames of 100 ms + 50 ms); max_duration_s only
# bounds a firmware that never sends !rig,end, which then fails on end_reason.
SELFTEST_MAX_DURATION_S = 10
SELFTEST_TIMEOUT_S = 60
SYNC_TOL_MS = 20
WIDTH_TOL_PCT = 1.0
WIDTH_TOL_MIN_US = 20.0       # two samples at 100 kHz
COMMON_EDGE_US = 10.0         # one sample: all eight rise in one register write
FRAME_SIGNAL = 7              # high exactly while the frame's load runs
# Default; the registry overrides it per rig (selftest_spread_pct). Separate
# jobs (reflash and power cycle each) spread 0.07-0.32 % on all four rigs
# (2026-10-10, two rounds of 5); in-job repeats of the previous firmware spread
# 0.03-0.20 %.
SPREAD_TOL_PCT = 0.5


def _by_signal(rows: list[dict]) -> dict[str, dict]:
    return {str(r.get("signal")): r for r in rows}


def _column(rows: list[dict], col: str) -> list[float]:
    by = _by_signal(rows)
    vals = (as_float(by.get(signal_name(n), {}).get(col)) for n in range(N_SIGNALS))
    return [v for v in vals if v is not None]


def sync_errors_ms(rows: list[dict]) -> tuple[float, float] | None:
    """(start, end) error in ms, positive = cut late; None without edges."""
    rises, falls = _column(rows, "t_first_rise_us"), _column(rows, "t_last_fall_us")
    duration = as_float(_by_signal(rows).get("total", {}).get("t_high_total_us"))
    if not rises or not falls or duration is None:
        return None
    start = SYNC_GAP_MS - min(rises) / 1000.0
    end = (duration - max(falls)) / 1000.0 - SYNC_GAP_MS
    return start, end


def frame_energy_uJ(rows: list[dict]) -> float | None:
    return as_float(_by_signal(rows).get(signal_name(FRAME_SIGNAL), {}).get("e_high_uJ"))


def spread_pct(values: list[float]) -> float:
    med = statistics.median(values)
    return 100.0 * statistics.pstdev(values) / med if med else float("inf")


def check_selftest_job(rows: list[dict], meta: dict) -> list[str]:
    """One selftest job: every signal FRAMES complete pulses of its width, a
    common rise, both cuts within SYNC_TOL_MS, ended by !rig,end, no clamp,
    no stream gap. A swapped or dead wire on any of D0..D7 fails."""
    problems: list[str] = []
    by = _by_signal(rows)
    rises = []
    for n in range(N_SIGNALS):
        name = signal_name(n)
        row = by.get(name)
        if row is None:
            problems.append(f"{name}: no row in channels.csv")
            continue
        if row.get("driven") != "yes":
            problems.append(f"{name}: not driven according to the spec line -- wrong firmware?")
        k = int(as_float(row.get("n_high")) or 0)
        if k != FRAMES:
            problems.append(f"{name}: {k} complete pulses, expected {FRAMES} -- wire swapped or dead?")
        t = as_float(row.get("t_high_us"))
        exp = width_ms(n) * 1000.0
        tol = max(exp * WIDTH_TOL_PCT / 100, WIDTH_TOL_MIN_US)
        if t is not None and abs(t - exp) > tol:
            problems.append(f"{name}: pulse {t:.0f} us, expected {exp:.0f} us (+-{tol:.0f} us) "
                            "-- wire swapped or dead?")
        r = as_float(row.get("t_first_rise_us"))
        if r is not None:
            rises.append(r)
    if len(rises) == N_SIGNALS and max(rises) - min(rises) > COMMON_EDGE_US:
        problems.append("no common rise of all eight signals (first rises "
                        + ", ".join(f"{x:.0f}" for x in rises) + " us)")
    sync = sync_errors_ms(rows)
    if sync is None:
        problems.append("sync errors not measurable: no edges or no total row")
    else:
        for label, err in zip(("start", "end"), sync):
            if abs(err) > SYNC_TOL_MS:
                problems.append(f"sync {label} error {err:+.1f} ms, limit +-{SYNC_TOL_MS} ms "
                                "(positive = cut late)")
    reason = meta.get("end_reason")
    if reason != "end":
        problems.append(f"end_reason = {reason}, expected end -- the firmware's !rig,end was not used")
    problems += clamp_problems(meta)
    if gap := stream_gap_problem(meta):
        problems.append(gap)
    return problems


def check_selftest_runs(per_job_e_uJ: list[float], entry: RigEntry,
                        arch: str = "arm") -> list[str]:
    """Across jobs: median frame energy of signal 7 in the registry band (if
    set) and its spread within the rig's limit. One value: band only.
    `arch` is that of the flashed ELF: the band is an Arm number."""
    if not per_job_e_uJ:
        return ["no run delivered a signal 7 energy"]
    problems: list[str] = []
    med = statistics.median(per_job_e_uJ)
    if len(per_job_e_uJ) >= 2:
        spread = spread_pct(per_job_e_uJ)
        tol = entry.selftest_spread_pct or SPREAD_TOL_PCT
        if spread > tol:
            problems.append(f"signal 7 e_high spread {spread:.3f} % over {len(per_job_e_uJ)} runs "
                            f"(limit {tol} %)")
    if arch == "arm" and entry.selftest_e_frame_uJ:
        lo, hi = entry.selftest_e_frame_uJ
        if not lo <= med <= hi:
            problems.append(f"signal 7 e_high {med:.2f} uJ outside band [{lo}, {hi}] uJ "
                            "(selftest_e_frame_uJ)")
    return problems


def _git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def selftest_manifest(entry: RigEntry) -> dict:
    return {
        "firmware": {"elf": SELFTEST_ELF, "git_sha": _git_sha(),
                     "config_id": SELFTEST_CONFIG_ID},
        "rig": {"dut": entry.dut, "rig_id": entry.rig_id},
        "measurement": {"max_duration_s": SELFTEST_MAX_DURATION_S,
                        "timeout_s": SELFTEST_TIMEOUT_S},
    }


def write_selftest_bundle(dest: pathlib.Path, elf: pathlib.Path,
                          entry: RigEntry) -> pathlib.Path:
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)   # staging/<user> is 0700
    dest.mkdir()
    shutil.copy2(elf, dest / SELFTEST_ELF)
    (dest / "manifest.toml").write_text(tomli_w.dumps(selftest_manifest(entry)))
    return dest
