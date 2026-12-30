"""rigctl: the submitter's view of the queue. Reads the filesystem only."""
from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as dt
import os
import pathlib
import pwd
import shlex
import shutil
import statistics
import sys
import tempfile
import time
import tomllib

from . import flash, version
from .channels import read_channels_csv
from .check import NotCheckable, check_results, incomplete_message
from .config import ConfigError, load_config
from .elf import ElfError, elf_arch
from .manifest import ManifestError, validate_bundle
from .registry import Registry, RegistryError, RigEntry, load_registry
from .selftest import (SELFTEST_ELF, check_selftest_job, check_selftest_runs, frame_energy_uJ,
                       spread_pct, sync_errors_ms, write_selftest_bundle)
from .spool import ERROR_FILE, Spool, SpoolError
from .targets import TARGETS

#: rigctl selftest without --elf looks here for rig_selftest-<dut>.elf (Arm)
#: or rig_selftest-<dut>-riscv.elf (one job checks all eight signals).
#: deploy/install.sh builds and copies it per DUT (firmware/build*/ is not in
#: git). No dut-agnostic fallback: two DUT types share the bench.
DEFAULT_SELFTEST_DIR = pathlib.Path(__file__).resolve().parent.parent / "firmware" / "build"
SELFTEST_POLL_S = 2.0         # spool poll while rigctl selftest waits for its runs


def default_selftest_elf(dut: str, build_dir: pathlib.Path | None = None, arch: str = "arm"
                         ) -> tuple[pathlib.Path | None, list[pathlib.Path]]:
    build_dir = build_dir or DEFAULT_SELFTEST_DIR
    suffix = "-riscv" if arch == "riscv" else ""
    candidates = [build_dir / f"rig_selftest-{dut}{suffix}.elf"]
    return next((c for c in candidates if c.is_file()), None), candidates


def current_user() -> str:
    """pwd, not getpass: getpass.getuser() trusts $LOGNAME/$USER, and this name
    becomes the job id, the job directory and thus part of the elf path that
    rig-run interpolates into openocd's Tcl."""
    return pwd.getpwuid(os.getuid()).pw_name


def _fmt(info) -> str:
    return (f"{info.state:<8} {info.job_id:<32} {info.rig_id or '-':<8} "
            f"{info.job.get('submitter', '?')}")


def _error_line(job_dir: pathlib.Path) -> str:
    err = job_dir / ERROR_FILE
    if not err.exists():
        return ""
    lines = err.read_text().strip().splitlines()
    return lines[0] if lines else ""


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


def _pending(infos: dict) -> list[str]:
    return [j for j, i in infos.items() if i is not None and i.state in ("queued", "running")]


def _selftest_dry_run(entry: RigEntry, reg: Registry, elf: pathlib.Path) -> int:
    """What a selftest on this rig would use, checked on this host, to find a
    broken setup without queueing a job. Never touches the spool. A pass does
    not cover the Tcl after openocd's `init`; only hardware runs that."""
    failed = False

    def report(check: str, reason: object = None) -> None:
        nonlocal failed
        failed |= reason is not None
        print(f"{check}: " + ("ok" if reason is None else f"FAIL: {reason}"))

    with tempfile.TemporaryDirectory() as tmp:
        try:
            validate_bundle(write_selftest_bundle(pathlib.Path(tmp) / "bundle", elf, entry), reg)
            report("bundle")
        except (ManifestError, RegistryError, OSError) as e:
            report("bundle", e)
    if entry.backend == "fake":
        print("openocd: skipped, backend fake")
        return 1 if failed else 0
    flasher = flash.OpenocdFlasher.from_entry(entry)
    job_elf = pathlib.Path("<job>") / SELFTEST_ELF      # the job dir does not exist yet
    for check, build in (("detect argv", flasher.detect_cmds),
                         ("program argv", lambda: [flasher.program_cmd(job_elf)])):
        try:
            cmds = build()
        except flash.FlashError as e:
            report(check, e)
            continue
        report(check)
        for cmd in cmds:
            print(f"  {shlex.join(cmd)}")
    try:
        passed = True
        for target, cmd in zip(flasher.candidates, flasher.config_check_cmds()):
            rc, out = flash.config_check(cmd)
            if rc == 0:
                continue
            passed = False
            report("openocd config", f"{target.dut}: openocd exit {rc}")
            for line in out.strip().splitlines()[-5:]:
                print(f"  {line}")
        if passed:
            report("openocd config")
    except flash.FlashError as e:
        report("openocd config", e)
    return 1 if failed else 0


def cmd_selftest(args, cfg, spool) -> int:
    if args.runs < 1:
        print(f"--runs must be >= 1, not {args.runs}", file=sys.stderr)
        return 2
    try:
        reg = load_registry(cfg.registry)
        entry = reg.get(args.rig_id)
    except RegistryError as e:
        print(str(e), file=sys.stderr)
        return 2
    arches = TARGETS[entry.dut].arches
    if args.arch not in arches:
        print(f"--arch {args.arch}: {entry.dut} runs {' or '.join(arches)} only",
              file=sys.stderr)
        return 2
    elf = args.elf
    if elf is None:
        elf, tried = default_selftest_elf(entry.dut, DEFAULT_SELFTEST_DIR, args.arch)
        if elf is None:
            print("selftest elf not found, tried: " + ", ".join(map(str, tried))
                  + " (rerun deploy/install.sh, or pass --elf)", file=sys.stderr)
            return 2
    elif not elf.is_file():
        print(f"selftest elf not found: {elf}", file=sys.stderr)
        return 2
    try:
        arch = elf_arch(elf)          # --elf may be built for another arch than --arch
    except (ElfError, OSError) as e:
        print(f"selftest elf: {e}", file=sys.stderr)
        return 2
    stamp = elf.with_name(elf.name + ".stamp")     # which firmware a FAIL refers to
    print(f"selftest elf {elf}" + (f" ({stamp.read_text().strip()})" if stamp.is_file() else ""))
    if args.dry_run:
        return _selftest_dry_run(entry, reg, elf)
    user = current_user()
    now = dt.datetime.now()
    job_ids: list[str] = []
    for i in range(1, args.runs + 1):
        # One single-span job per run; the suffix keeps the names apart within a second.
        dest = spool.staging / user / f"selftest-{now:%Y%m%d-%H%M%S}-{i}"
        try:
            write_selftest_bundle(dest, elf, entry)
            validate_bundle(dest, reg)
            job_ids.append(spool.submit(dest, user))
        except (ManifestError, RegistryError, SpoolError, OSError) as e:
            print(f"selftest submit refused: {e}", file=sys.stderr)
            # Nothing else cleans staging; a failed cleanup must not hide the refusal.
            # FileExistsError: dest is another selftest's, started in the same second.
            if not isinstance(e, FileExistsError):
                shutil.rmtree(dest, ignore_errors=True)
            # All runs or none: a partial series has no spread to judge.
            for jid in job_ids:
                with contextlib.suppress(SpoolError, OSError):
                    spool.cancel_queued(jid, "selftest submit aborted")
            return 2
    for i, jid in enumerate(job_ids, 1):
        print(f"selftest run {i}/{args.runs}: job {jid}")
    print(f"selftest: {args.runs} run(s) pinned to {entry.rig_id}, waiting up to {args.wait}s ...")
    t_end = time.monotonic() + args.wait
    infos = {jid: spool.find(jid) for jid in job_ids}
    while _pending(infos) and time.monotonic() < t_end:
        time.sleep(SELFTEST_POLL_S)
        infos = {jid: spool.find(jid) for jid in job_ids}
    if left := _pending(infos):
        print(f"selftest gave up after {args.wait}s: "
              + ", ".join(f"{j} is {infos[j].state}" for j in left), file=sys.stderr)
        return 1
    print("sync errors: positive = the cut lies later than the firmware's request")
    problems: list[str] = []
    energies: list[float] = []
    for i, jid in enumerate(job_ids, 1):
        info = infos[jid]
        tag = f"run {i} ({jid})"
        if info is None or info.state != "done":
            state = info.state if info else "missing"
            detail = _error_line(info.path) if info else ""
            problems.append(f"{tag}: job {state}" + (f": {detail}" if detail else ""))
            continue
        res = info.path / "results"
        try:
            rows = read_channels_csv(res / "channels.csv")
            meta = tomllib.loads((res / "meta.toml").read_text())
            job_problems = check_selftest_job(rows, meta)
        except (OSError, csv.Error, ValueError, TypeError, KeyError) as e:
            problems.append(f"{tag}: cannot read results: {e}")
            continue
        problems += [f"{tag}: {p}" for p in job_problems]
        sync, e_frame = sync_errors_ms(rows), frame_energy_uJ(rows)
        print(f"{tag}: "
              + (f"sync start {sync[0]:+.1f} ms, end {sync[1]:+.1f} ms" if sync
                 else "sync not measurable")
              + (f", signal 7 e_high {e_frame:.2f} uJ" if e_frame is not None else ""))
        if e_frame is not None:
            energies.append(e_frame)
    if len(energies) >= 2:
        print(f"signal 7 e_high over {len(energies)} runs: spread {spread_pct(energies):.3f} %")
    elif len(energies) == 1:
        print("note: spread not checked, it needs two runs")
    if arch == "riscv" and energies:
        print(f"signal 7 e_high median {statistics.median(energies):.2f} uJ "
              "(RISC-V: registry band is for Arm runs, not checked)")
    problems += check_selftest_runs(energies, entry, arch)
    if problems:
        print(f"selftest FAILED on {entry.rig_id} (wiring {entry.wiring}):")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"selftest PASSED on {entry.rig_id} (wiring {entry.wiring}): {args.runs} run(s)")
    return 0


def cmd_check(args, cfg, spool) -> int:
    info = spool.find(args.job_id)
    if info is None:
        print(f"unknown job {args.job_id}", file=sys.stderr)
        return 2
    res = info.path / "results"
    if info.state != "done":
        print(f"check: job is {info.state}: {_error_line(info.path)}")
        if info.state == "failed":
            # A killed rig-run leaves a provisional meta; say how much trace survived.
            with contextlib.suppress(OSError, ValueError):
                if tomllib.loads((res / "meta.toml").read_text()).get("end_reason") == "incomplete":
                    print(f"check: {incomplete_message(res)}")
        return 1
    try:
        problems, notes = check_results(res)
    except NotCheckable as e:
        print(f"check: {args.job_id}: {e}")
        return 1
    except (OSError, csv.Error, ValueError, TypeError, KeyError) as e:
        # A corrupt results file is a message, not a traceback.
        print(f"check: cannot read results of {args.job_id}: {e}", file=sys.stderr)
        return 1
    if problems:
        print(f"check FAILED for {args.job_id}:")
        for p in problems:
            print(f"  - {p}")
    else:
        print(f"check PASSED: {info.path}")
    for n in notes:
        print(f"  note: {n}")
    return 1 if problems else 0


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
    p = sub.add_parser("selftest", help="N single-span selftest jobs pinned to a rig, checked "
                                        "each and across runs")
    p.add_argument("rig_id")
    p.add_argument("--elf", type=pathlib.Path, default=None,
                   help="default: rig_selftest-<dut>.elf (arm) or rig_selftest-<dut>-riscv.elf "
                        f"in {DEFAULT_SELFTEST_DIR}")
    p.add_argument("--arch", choices=("arm", "riscv"), default="arm",
                   help="which default elf to flash (default arm)")
    p.add_argument("--runs", type=int, default=5, help="jobs to submit (default 5)")
    p.add_argument("--wait", type=int, default=900, help="seconds to wait for all runs")
    p.add_argument("--dry-run", action="store_true",
                   help="check ELF, bundle, openocd argv and config on this host; submits nothing")
    p.set_defaults(fn=cmd_selftest)
    p = sub.add_parser("check", help="generic verdict on a finished job's results")
    p.add_argument("job_id"); p.set_defaults(fn=cmd_check)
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
