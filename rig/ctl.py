"""rigctl: the submitter's view of the queue. Reads the filesystem only."""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import pathlib
import pwd
import sys
import time
import tomllib

from .check import check_job, read_uart_csv
from . import plot, version
from .config import ConfigError, load_config
from .manifest import ManifestError, validate_bundle
from .registry import RegistryError, load_registry
from .results import read_energy_csv
from .selftest import check_selftest, write_selftest_bundle
from .spool import ERROR_FILE, Spool, SpoolError

#: rigctl selftest without --elf looks here for rig_selftest-<dut>.elf, then
#: rig_selftest.elf. deploy/install.sh copies the builds from the admin's
#: checkout (firmware/build*/ is not in git).
DEFAULT_SELFTEST_DIR = pathlib.Path(__file__).resolve().parent.parent / "firmware" / "build"


def default_selftest_elf(dut: str, build_dir: pathlib.Path | None = None
                         ) -> tuple[pathlib.Path | None, list[pathlib.Path]]:
    build_dir = build_dir or DEFAULT_SELFTEST_DIR
    candidates = [build_dir / f"rig_selftest-{dut}.elf", build_dir / "rig_selftest.elf"]
    return next((c for c in candidates if c.is_file()), None), candidates


def current_user() -> str:
    """pwd, not getpass: getpass.getuser() trusts $LOGNAME/$USER, and this name
    becomes the job id, the job directory and thus part of the elf path that
    rig-run interpolates into openocd's Tcl."""
    return pwd.getpwuid(os.getuid()).pw_name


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
        # spool.finish writes error.txt for a successful job too when it has
        # something to note (job.toml lost mid-run): a note, not a failure.
        label = "error:" if info.state == "failed" else "note: "
        print(f"{label}     " + err.read_text().strip().splitlines()[0])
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


def cmd_selftest(args, cfg, spool) -> int:
    if args.repeats < 1:
        print(f"--repeats must be >= 1, not {args.repeats}", file=sys.stderr)
        return 2
    try:
        reg = load_registry(cfg.registry)
        entry = reg.get(args.rig_id)
    except RegistryError as e:
        print(str(e), file=sys.stderr)
        return 2
    elf = args.elf
    if elf is None:
        elf, tried = default_selftest_elf(entry.dut, DEFAULT_SELFTEST_DIR)
        if elf is None:
            print("selftest elf not found, tried: " + ", ".join(map(str, tried))
                  + " (build firmware/ and rerun deploy/install.sh, or pass --elf)",
                  file=sys.stderr)
            return 2
    elif not elf.is_file():
        print(f"selftest elf not found: {elf}", file=sys.stderr)
        return 2
    user = current_user()
    dest = spool.staging / user / f"selftest-{dt.datetime.now():%Y%m%d-%H%M%S}"
    try:
        write_selftest_bundle(dest, elf, entry, args.repeats)
        validate_bundle(dest, reg)
        job_id = spool.submit(dest, user)
    except (ManifestError, RegistryError, SpoolError, OSError) as e:
        print(f"selftest submit refused: {e}", file=sys.stderr)
        return 2
    print(f"selftest job {job_id} on {entry.rig_id}, waiting up to {args.wait}s ...")
    t_end = time.monotonic() + args.wait
    info = spool.find(job_id)
    while info and info.state in ("queued", "running") and time.monotonic() < t_end:
        time.sleep(2.0)
        info = spool.find(job_id)
    if info is not None and info.state in ("queued", "running"):
        print(f"selftest gave up after {args.wait}s, job {job_id} is {info.state}",
              file=sys.stderr)
        return 1
    if info is None or info.state != "done":
        state = info.state if info else "missing"
        err = (info.path / ERROR_FILE) if info else None
        detail = err.read_text().strip() if err and err.exists() else ""
        print(f"selftest {state}: {detail}", file=sys.stderr)
        return 1
    problems = check_selftest(read_energy_csv(info.path / "results" / "energy.csv"), entry)
    if problems:
        print(f"selftest FAILED on {entry.rig_id} (wiring {entry.wiring}):")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"selftest PASSED on {entry.rig_id} (wiring {entry.wiring}): {info.path}")
    return 0


def cmd_check(args, cfg, spool) -> int:
    info = spool.find(args.job_id)
    if info is None:
        print(f"unknown job {args.job_id}", file=sys.stderr)
        return 2
    if info.state != "done":
        err = info.path / ERROR_FILE
        detail = err.read_text().strip().splitlines()[0] if err.exists() else ""
        print(f"check: job is {info.state}: {detail}")
        return 1
    res = info.path / "results"
    try:
        rows = read_energy_csv(res / "energy.csv")
        meta = tomllib.loads((res / "meta.toml").read_text())
        wins = read_uart_csv(res / "uart.csv") if (res / "uart.csv").exists() else {}
        problems = check_job(rows, meta, wins)
    except (OSError, csv.Error, ValueError, TypeError, KeyError) as e:
        # A corrupt results file is a message, not a traceback: an empty repeat cell
        # makes check_job's sorted() raise TypeError, a truncated line csv.Error.
        print(f"check: cannot read results of {args.job_id}: {e}", file=sys.stderr)
        return 1
    if problems:
        print(f"check FAILED for {args.job_id}:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"check PASSED: {info.path}")
    return 0


def cmd_plot(args, cfg, spool) -> int:
    info = spool.find(args.job_id)
    if info is None:
        print(f"unknown job {args.job_id}", file=sys.stderr)
        return 2
    res = info.path / "results"
    trace = res / f"trace_{args.repeat}.npz"
    if not trace.is_file():
        print(f"plot: no {trace.name} in {res} (raw traces are deleted after "
              "trace_retention_days)", file=sys.stderr)
        return 1
    try:
        meta = tomllib.loads((res / "meta.toml").read_text())
        markers = {name: int(str(ch).lstrip("Dd")) for name, ch in meta["markers"].items()}
    except (OSError, ValueError, KeyError) as e:
        print(f"plot: cannot read meta.toml of {args.job_id}: {e}", file=sys.stderr)
        return 1
    # results/ belongs to rigd and is read-only for submitters: write here, not there.
    out = args.out or pathlib.Path.cwd() / f"{args.job_id}_plot_{args.repeat}.html"
    try:
        out.write_text(plot.build_html(trace, markers, f"{args.job_id} repeat {args.repeat}"))
    except OSError as e:
        print(f"plot: cannot write {out}: {e}", file=sys.stderr)
        return 1
    print(out)
    return 0


def cmd_version(args, cfg, spool) -> int:
    for line in version.describe(args.install_dir, args.state):
        print(line)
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
    p = sub.add_parser("selftest"); p.add_argument("rig_id")
    p.add_argument("--elf", type=pathlib.Path, default=None,
                   help=f"default: rig_selftest-<dut>.elf or rig_selftest.elf in {DEFAULT_SELFTEST_DIR}")
    p.add_argument("--repeats", type=int, default=10)
    p.add_argument("--wait", type=int, default=900)
    p.set_defaults(fn=cmd_selftest)
    p = sub.add_parser("check", help="plausibility verdict for a done benchmark job")
    p.add_argument("job_id"); p.set_defaults(fn=cmd_check)
    p = sub.add_parser("plot", help="raw trace of one repeat as a zoomable HTML page")
    p.add_argument("job_id")
    p.add_argument("--repeat", type=int, default=0)
    p.add_argument("--out", type=pathlib.Path, default=None, help="default: ./<job-id>_plot_<repeat>.html")
    p.set_defaults(fn=cmd_plot)
    p = sub.add_parser("version", help="installed version, selftest elfs, newest tag on GitHub")
    p.add_argument("--install-dir", type=pathlib.Path, default=version.DEFAULT_INSTALL_DIR)
    p.add_argument("--state", type=pathlib.Path, default=version.DEFAULT_STATE,
                   help="state file written by rig-version-check")
    p.set_defaults(fn=cmd_version)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(str(e), file=sys.stderr)
        return 2
    try:
        return args.fn(args, cfg, Spool(cfg.spool))
    except PermissionError as e:
        # Spool dirs are 2770 root:rigusers (spec §7). Not being in the group
        # yet (or a login older than the usermod) is the everyday cause.
        print(f"no access to the spool: {e}\n"
              "you need to be in group rigusers (ask the admin), and the group only "
              "applies to sessions started after that: log out and back in.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
