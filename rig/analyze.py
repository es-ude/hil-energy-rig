"""rig-analyze: recompute a job's channels.csv from its stored trace (spec §9).
    uv run rig-analyze <job-dir>
Generic: the driven signals come from meta.toml ([signals."signal n"].driven);
energy_uJ and i_mean_uA in meta follow the new total row. Works on incomplete
results (a killed rig-run leaves a readable trace) and is the recovery path for
job_status = "analysis_error". Results of rig versions before 0.5.0 (repeat
traces, no end_reason in meta) are not re-analysable."""
from __future__ import annotations

import argparse
import os
import pathlib
import sys
import tomllib

from .channels import analyze_trace, write_channels_csv
from .results import apply_total_row, write_meta
from .signals import N_SIGNALS, signal_name
from .trace import TRACE_FILES, open_trace

EARLIER_VERSION = "result from an earlier rig version; not re-analysable (rerun the job)"


def driven_signals(meta: dict) -> frozenset[int]:
    table = meta.get("signals")
    if not isinstance(table, dict):
        raise ValueError("meta.toml has no [signals] table")
    return frozenset(n for n in range(N_SIGNALS)
                     if table.get(signal_name(n), {}).get("driven") is True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rig-analyze", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job_dir", type=pathlib.Path)
    args = ap.parse_args(argv)
    res = args.job_dir / "results"
    try:
        meta = tomllib.loads((res / "meta.toml").read_text())
    except (OSError, ValueError) as e:
        print(f"rig-analyze: {e}", file=sys.stderr)
        return 1
    if "end_reason" not in meta:
        print(f"rig-analyze: {args.job_dir}: {EARLIER_VERSION}", file=sys.stderr)
        return 1
    missing = [name for name in TRACE_FILES if not (res / name).is_file()]
    if missing:
        print(f"rig-analyze: trace files missing: {', '.join(missing)} "
              "(pruned by trace retention?)", file=sys.stderr)
        return 1
    try:
        driven = driven_signals(meta)
        cur, bits, notes = open_trace(res)
        for note in notes:
            print(f"warning: {note}", file=sys.stderr)
        rows = analyze_trace(cur, bits, driven)
        # Temp + replace: an interrupted run must not leave half a channels.csv.
        tmp = res / "channels.csv.tmp"
        write_channels_csv(tmp, rows)
        os.replace(tmp, res / "channels.csv")
        total = next(r for r in rows if r["signal"] == "total")
        apply_total_row(meta, total)
        if meta.get("job_status") == "analysis_error":
            # The span was measured fine, only the analysis failed: recovered.
            meta["job_status"] = "ok"
            print("job_status: analysis_error -> ok")
        write_meta(res / "meta.toml", meta)
    except (OSError, ValueError, KeyError, StopIteration) as e:
        print(f"rig-analyze: {e}", file=sys.stderr)
        return 1
    print(f"channels.csv: {res / 'channels.csv'} ({len(cur)} samples)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
