"""rigctl check: the generic verdict on a finished job's results (spec §9).
Problems fail the check; notes (quiet signals, ignored control words, reboots,
trace-file remarks) are printed but do not. Nothing here knows what a signal
means; the selftest reuses the meta checks."""
from __future__ import annotations

import collections
import csv
import pathlib
import tomllib

from .channels import SCHEMA, read_channels_csv
from .signals import N_SIGNALS, signal_name
from .trace import TRACE_FILES, open_trace

# The trace is not required: rigd deletes both files after trace_retention_days
# (spool.prune_traces), and the verdict rests on these three.
REQUIRED_FILES = ("meta.toml", "channels.csv", "uart.csv")
OK_END_REASONS = ("end", "max_duration")
CLAMP_KEYS = ("start_cut_clamped_ms", "end_cut_clamped_ms")
# Lost USB samples raise the offset estimate between the two cuts (spec §6).
# Below ~20 ms the estimator cannot tell a gap from read jitter; beyond that,
# more than 100 ppm of the span is more than PPK2-vs-host drift.
STREAM_GAP_MIN_MS = 20.0
STREAM_GAP_PPM = 100.0


class NotCheckable(Exception):
    """The result cannot be judged: written by an earlier rig version, or left
    incomplete by a killed rig-run."""


def as_float(v) -> float | None:
    """A channels.csv / meta cell as float; empty cells are None."""
    return None if v is None or v == "" else float(v)


def stream_gap_tol_ms(duration_s: float) -> float:
    return max(STREAM_GAP_MIN_MS, STREAM_GAP_PPM * 1e-6 * duration_s * 1e3)


def stream_gap_problem(meta: dict) -> str | None:
    gap, duration = meta.get("stream_gap_ms"), meta.get("duration_s")
    if gap is None or duration is None:
        return "meta.toml has no stream_gap_ms / duration_s"
    tol = stream_gap_tol_ms(float(duration))
    # Signed (o_end - o_start); a large negative value is no less suspect.
    if abs(float(gap)) > tol:
        return (f"stream gap {float(gap):+.1f} ms over the span (limit +-{tol:.1f} ms): "
                "the PPK2 stream lost samples")
    return None


def clamp_problems(meta: dict) -> list[str]:
    return [f"{key.split('_')[0]} cut clamped by {float(meta[key]):.1f} ms"
            for key in CLAMP_KEYS if key in meta]


def incomplete_message(res: pathlib.Path) -> str:
    try:
        cur, _, _ = open_trace(res)
        readable = f"trace readable up to {len(cur)} samples"
    except (OSError, ValueError) as e:
        readable = f"trace not readable: {e}"
    return f"incomplete (process killed); {readable}"


def _channel_findings(rows: list[dict]) -> tuple[list[str], list[str]]:
    schemas = sorted({str(r.get("schema")) for r in rows})
    if schemas != [str(SCHEMA)]:
        return [f"channels.csv schema {', '.join(schemas) or 'none'}, expected {SCHEMA}"], []
    names = sorted(str(r.get("signal")) for r in rows)
    expected = sorted([signal_name(n) for n in range(N_SIGNALS)] + ["total"])
    problems = [] if names == expected else [f"channels.csv rows {names}, expected {expected}"]
    notes = [f"{r['signal']}: driven but no edges" for r in rows
             if r.get("signal") != "total" and r.get("driven") == "yes"
             and not as_float(r.get("edges"))]
    return problems, notes


def _event_notes(path: pathlib.Path) -> list[str]:
    counts: collections.Counter[str] = collections.Counter()
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            event = row.get("event") or ""
            if event.startswith("ignored:") or event == "reboot":
                counts[event] += 1
    return [f"uart: {event} x{n}" + (" -- the DUT reset during the span" if event == "reboot" else "")
            for event, n in sorted(counts.items())]


def check_results(res: pathlib.Path) -> tuple[list[str], list[str]]:
    """(problems, notes) for <job>/results. Raises NotCheckable for results of
    an earlier rig version and for incomplete ones."""
    if not (res / "meta.toml").is_file():
        return ["results/meta.toml missing"], []
    meta = tomllib.loads((res / "meta.toml").read_text())
    if "end_reason" not in meta:
        raise NotCheckable("result from an earlier rig version; not checkable")
    if meta["end_reason"] == "incomplete":
        raise NotCheckable(incomplete_message(res))
    problems = [f"results/{name} missing" for name in REQUIRED_FILES if not (res / name).is_file()]
    notes: list[str] = []
    reason = meta["end_reason"]
    if reason not in OK_END_REASONS:
        problems.append(f"end_reason = {reason}" + (f": {meta['error']}" if meta.get("error") else ""))
    if meta.get("job_status") != "ok":
        problems.append(f"job_status = {meta.get('job_status')}")
    if meta.get("ended_by_wall_clock"):
        problems.append("ended by the wall-clock backstop: the PPK2 stream lost samples")
    problems += clamp_problems(meta)
    if gap := stream_gap_problem(meta):
        problems.append(gap)
    if (res / "channels.csv").is_file():
        p, n = _channel_findings(read_channels_csv(res / "channels.csv"))
        problems += p
        notes += n
    if (res / "uart.csv").is_file():
        notes += _event_notes(res / "uart.csv")
    traces = [name for name in TRACE_FILES if (res / name).is_file()]
    if len(traces) == len(TRACE_FILES):
        notes += open_trace(res)[2]
    elif traces:                        # retention removes both; one alone is damage
        problems += [f"results/{name} missing" for name in TRACE_FILES if name not in traces]
    else:
        notes.append("raw trace pruned (trace_retention_days)")
    return problems, notes
