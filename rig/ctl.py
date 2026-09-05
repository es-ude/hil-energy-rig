"""rigctl: the submitter's view of the queue. Reads the filesystem only."""
from __future__ import annotations

import argparse
import getpass
import pathlib
import sys

from .config import ConfigError, load_config
from .manifest import ManifestError, validate_bundle
from .registry import RegistryError, load_registry
from .spool import ERROR_FILE, Spool, SpoolError


def current_user() -> str:
    return getpass.getuser()


def _fmt(info) -> str:
    return (f"{info.state:<8} {info.job_id:<32} {info.rig_id or '-':<8} "
            f"{info.job.get('submitter', '?')}")


def cmd_submit(args, cfg, spool) -> int:
    bundle = pathlib.Path(args.bundle).resolve()
    try:
        validate_bundle(bundle, load_registry(cfg.registry))
        job_id = spool.submit(bundle, current_user())
    except (ManifestError, RegistryError, SpoolError, OSError) as e:
        print(f"submit refused: {e}", file=sys.stderr)
        return 2
    print(job_id)
    return 0


def cmd_list(args, cfg, spool) -> int:
    for info in spool.queued() + spool.running_jobs() + spool.finished(args.limit):
        print(_fmt(info))
    return 0


def cmd_status(args, cfg, spool) -> int:
    info = spool.find(args.job_id)
    if info is None:
        print(f"unknown job {args.job_id}", file=sys.stderr)
        return 1
    print(_fmt(info))
    print(f"path:      {info.path}")
    for key in ("submitted", "started", "finished"):
        if key in info.job:
            print(f"{key + ':':<10} {info.job[key]}")
    err = info.path / ERROR_FILE
    if err.exists():
        print("error:     " + err.read_text().strip().splitlines()[0])
    return 0


def cmd_cancel(args, cfg, spool) -> int:
    info = spool.find(args.job_id)
    if info is None:
        print(f"unknown job {args.job_id}", file=sys.stderr)
        return 1
    owner = info.job.get("submitter")
    me = current_user()
    if owner != me and not args.force:
        print(f"{args.job_id} belongs to {owner}, not {me}; use --force", file=sys.stderr)
        return 1
    note = f"canceled by {me}"
    try:
        if info.state == "queued":
            spool.cancel_queued(args.job_id, note)
        elif info.state == "running":
            spool.request_cancel(args.job_id, note)
        else:
            print(f"{args.job_id} already {info.state}", file=sys.stderr)
            return 1
    except SpoolError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(f"{args.job_id}: {'canceled' if info.state == 'queued' else 'cancel requested'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="rigctl")
    ap.add_argument("--config", type=pathlib.Path, default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("submit"); p.add_argument("bundle"); p.set_defaults(fn=cmd_submit)
    p = sub.add_parser("list"); p.add_argument("--limit", type=int, default=20); p.set_defaults(fn=cmd_list)
    p = sub.add_parser("status"); p.add_argument("job_id"); p.set_defaults(fn=cmd_status)
    p = sub.add_parser("cancel"); p.add_argument("job_id"); p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_cancel)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(str(e), file=sys.stderr)
        return 2
    return args.fn(args, cfg, Spool(cfg.spool))


if __name__ == "__main__":
    sys.exit(main())
