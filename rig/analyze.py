"""rig-analyze: re-run a job's analysis profile on its stored results (spec §4.5).
    uv run rig-analyze <job-dir> [--profile NAME]"""
from __future__ import annotations

import argparse
import logging
import pathlib
import sys
import tomllib

from .capture import CaptureError, load_capture
from .profiles import ProfileError, get_profile
from .profiles.train_steps.analysis import AnalysisError
from .results import write_meta
from .uart import SpecError


def _stderr_log() -> logging.Logger:
    log = logging.getLogger("rig-analyze")
    if not log.handlers:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rig-analyze", description=__doc__)
    ap.add_argument("job_dir", type=pathlib.Path)
    ap.add_argument("--profile")
    args = ap.parse_args(argv)
    res = args.job_dir / "results"
    try:
        meta = tomllib.loads((res / "meta.toml").read_text())
        profile = get_profile(args.profile or meta.get("profile"))
        cap = load_capture(args.job_dir)
        profile.validate(cap.spec, cap.manifest)
        for w in profile.analyze(cap, meta, _stderr_log()):
            print(f"warning: {w}", file=sys.stderr)
        meta["profile"] = profile.NAME
        write_meta(res / "meta.toml", meta)
    except KeyError as e:
        print(f"unknown profile {e}", file=sys.stderr)
        return 2
    except (OSError, ValueError, CaptureError, ProfileError, AnalysisError, SpecError) as e:
        print(f"rig-analyze: {e}", file=sys.stderr)
        return 1
    print(f"{profile.NAME}: {res}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
