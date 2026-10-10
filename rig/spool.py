"""Filesystem spool: the directory a job sits in IS its status (spec §4).

Lifecycle: staging/<user>/<bundle> --submit--> queue/<job-id>
           --claim--> running/<rig-id>/<job-id> --finish--> done/ | failed/
Every transition is a single os.rename inside one filesystem.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import errno
import os
import pathlib
import re
import secrets
import stat
import time
import tomllib

import tomli_w

from . import __version__
from .manifest import ManifestError, load_manifest

STATES = ("queued", "running", "done", "failed")
JOB_FILE = "job.toml"
ERROR_FILE = "error.txt"
CANCEL_FILE = "cancel.request"
#: Raw traces, pruned by retention: the .npy span files (spec 2026-10-09 §8) and the
#: per-repeat .npz files of results written before 0.5.0, which still sit in done/.
TRACE_GLOBS = ("results/trace_*.npy", "results/trace_*.npz")
#: Written by rig-run when the measurement starts (spec §5.4; t_mono, t_wall,
#: max_duration_s). rigd reads only its mtime (watchdog stage 2): rig-run's t_mono
#: is another process's clock. rig/run.py imports this, so both use one path.
#: Internal, not a result: Spool.finish removes it, after rigd has reaped rig-run,
#: so a marker file (or symlink) never reaches done/ or failed/. A directory in its
#: place is left alone on purpose: rig-run never creates one, and deleting a tree
#: someone else put there is worse than keeping it.
MEASURING_MARKER = "results/.measuring"


class SpoolError(RuntimeError):
    pass


def _iso(t: dt.datetime) -> str:
    return t.replace(microsecond=0).isoformat()


#: A submitter name ends up in the job id, in the job DIRECTORY name and thus in the
#: elf path that rig-run interpolates into openocd's Tcl. Anything but a plain POSIX
#: user name is refused here, so a spoofed $USER can neither escape queue/ with "../"
#: nor close the Tcl brace in `program {path}`.
SUBMITTER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}\Z")


def check_submitter(submitter: str) -> str:
    if not SUBMITTER_RE.match(submitter or ""):
        raise SpoolError(f"invalid submitter name {submitter!r}")
    return submitter


def make_job_id(submitter: str, now: dt.datetime, rand: str | None = None) -> str:
    check_submitter(submitter)
    rand = rand or secrets.token_hex(2)
    return f"{now:%Y%m%d-%H%M%S}-{submitter}-{rand}"


def read_job(job_dir: pathlib.Path) -> dict:
    return tomllib.loads((job_dir / JOB_FILE).read_text())


def write_job(job_dir: pathlib.Path, data: dict) -> None:
    tmp = job_dir / (JOB_FILE + ".tmp")
    tmp.write_text(tomli_w.dumps(data))
    os.replace(tmp, job_dir / JOB_FILE)


def _grant_group(path: pathlib.Path, gid: int) -> None:
    """chgrp + g+rwX, recursively. Files made under staging/<user> (0700) carry
    the user's primary group; rigd reads them only via the rigusers group.
    Restrictive user umasks must not break the pipeline either."""
    for p in [path, *path.rglob("*")]:
        if p.is_symlink():                      # rejected by validate_bundle; never follow
            continue
        st = os.stat(p)
        if st.st_gid != gid:
            os.chown(p, -1, gid)
        add = stat.S_IRGRP | stat.S_IWGRP
        if stat.S_ISDIR(st.st_mode) or st.st_mode & stat.S_IXUSR:
            add |= stat.S_IXGRP
        os.chmod(p, stat.S_IMODE(st.st_mode) | add)


@dataclasses.dataclass
class JobInfo:
    job_id: str
    state: str
    rig_id: str | None
    path: pathlib.Path
    job: dict


class Spool:
    def __init__(self, root: pathlib.Path):
        self.root = pathlib.Path(root)
        self.staging = self.root / "staging"
        self.queue = self.root / "queue"
        self.running = self.root / "running"
        self.done = self.root / "done"
        self.failed = self.root / "failed"

    def ensure_layout(self) -> None:
        for d in (self.staging, self.queue, self.running, self.done, self.failed):
            d.mkdir(parents=True, exist_ok=True)

    # -- submit -----------------------------------------------------------

    def submit(self, bundle: pathlib.Path, submitter: str,
               now: dt.datetime | None = None) -> str:
        now = now or dt.datetime.now()
        check_submitter(submitter)          # before anything is written into the bundle
        try:
            load_manifest(bundle)
        except ManifestError as e:
            raise SpoolError(str(e)) from None
        for _ in range(3):                  # 4 hex digits: a collision is a retry, not an error
            job_id = make_job_id(submitter, now)
            target = self.queue / job_id
            if not target.exists():
                break
        else:
            raise SpoolError(f"job id collision: {job_id}")
        write_job(bundle, {"job_id": job_id, "submitter": submitter,
                           "submitted": _iso(now)})
        _grant_group(bundle, os.stat(self.queue).st_gid)
        try:
            os.rename(bundle, target)      # atomic: the queue never sees partial uploads
        except OSError as e:
            # The job.toml we just wrote would make every retry fail with
            # "bundle must not contain job.toml"; take it back out.
            with contextlib.suppress(OSError):
                (bundle / JOB_FILE).unlink()
            if e.errno == errno.EXDEV:
                raise SpoolError(
                    "bundle must live on the same filesystem as the spool: "
                    "rsync it into staging/<user>/ first") from None
            raise SpoolError(f"submit {bundle.name}: {e}") from None
        return job_id

    # -- queries ----------------------------------------------------------

    def _info(self, path: pathlib.Path, state: str, rig_id: str | None) -> JobInfo:
        try:
            job = read_job(path)
        except (OSError, tomllib.TOMLDecodeError):
            job = {}
        return JobInfo(path.name, state, rig_id, path, job)

    def queued(self) -> list[JobInfo]:
        dirs = sorted(p for p in self.queue.iterdir() if p.is_dir())
        return [self._info(p, "queued", None) for p in dirs]

    def running_jobs(self) -> list[JobInfo]:
        out = []
        for rig_dir in sorted(p for p in self.running.iterdir() if p.is_dir()):
            for p in sorted(q for q in rig_dir.iterdir() if q.is_dir()):
                out.append(self._info(p, "running", rig_dir.name))
        return out

    def finished(self, limit: int = 50) -> list[JobInfo]:
        items = [(p, "done") for p in self.done.iterdir() if p.is_dir()]
        items += [(p, "failed") for p in self.failed.iterdir() if p.is_dir()]
        items.sort(key=lambda t: t[0].name, reverse=True)
        out = []
        for p, s in items[:limit]:
            info = self._info(p, s, None)
            info.rig_id = info.job.get("rig_id")
            out.append(info)
        return out

    def find(self, job_id: str) -> JobInfo | None:
        if (self.queue / job_id).is_dir():
            return self._info(self.queue / job_id, "queued", None)
        for rig_dir in self.running.iterdir():
            if (rig_dir / job_id).is_dir():
                return self._info(rig_dir / job_id, "running", rig_dir.name)
        for state, base in (("done", self.done), ("failed", self.failed)):
            if (base / job_id).is_dir():
                info = self._info(base / job_id, state, None)
                info.rig_id = info.job.get("rig_id")
                return info
        return None

    # -- transitions ------------------------------------------------------

    def claim(self, job_id: str, rig_id: str, wiring: int) -> pathlib.Path:
        src = self.queue / job_id
        if not src.is_dir():
            raise SpoolError(f"{job_id} is not queued")
        try:
            job = read_job(src)
            job.update(rig_id=rig_id, wiring=wiring, rigd_version=__version__,
                       started=_iso(dt.datetime.now()))
            write_job(src, job)
        except (OSError, ValueError) as e:
            # read_job raises TOMLDecodeError/OSError, not SpoolError; unmapped it
            # escapes rigd's tick, and the oldest queued job blocks its rig forever.
            raise SpoolError(f"claim {job_id}: unreadable job.toml: {e}") from None
        dst = self.running / rig_id / job_id
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(src, dst)
        except OSError as e:
            raise SpoolError(f"claim {job_id} for {rig_id}: {e}") from None
        return dst

    def finish(self, rig_id: str, job_id: str, ok: bool,
               error: str | None = None) -> pathlib.Path:
        src = self.running / rig_id / job_id
        if not src.is_dir():
            raise SpoolError(f"{job_id} is not running on {rig_id}")
        # A job must leave running/ even when its metadata is gone (deleted job.toml,
        # ENOSPC in write_job): otherwise the rig stays occupied and rigd's tick keeps
        # raising forever. Write what we can, note the rest, rename regardless.
        notes = []
        try:
            job = read_job(src)
        except (OSError, ValueError) as e:
            job, notes = {}, [f"job.toml unreadable at finish: {e}"]
        job["finished"] = _iso(dt.datetime.now())
        try:
            write_job(src, job)
        except OSError as e:
            notes.append(f"job.toml not written at finish: {e}")
        if not ok or notes:
            text = "\n".join(([error or "failed"] if not ok else []) + notes)
            with contextlib.suppress(OSError):
                (src / ERROR_FILE).write_text(text + "\n")
        # The watchdog marker is internal (MEASURING_MARKER); rig-run has exited.
        # unlink never follows a symlink; a directory stays (IsADirectoryError).
        with contextlib.suppress(OSError):
            (src / MEASURING_MARKER).unlink(missing_ok=True)
        dst = (self.done if ok else self.failed) / job_id
        try:
            os.rename(src, dst)
        except OSError as e:
            raise SpoolError(f"finish {job_id} on {rig_id}: {e}") from None
        return dst

    # -- retention --------------------------------------------------------

    def prune_traces(self, max_age_s: float, now: float | None = None) -> int:
        """Delete raw PPK2 traces older than max_age_s from done/ and failed/.

        The trace is the only thing that grows (~1.8 GB per hour of span at
        100 kS/s); channels.csv, meta.toml, uart.csv and run.log stay, so a job
        remains inspectable after its evidence is gone. Age = file mtime, i.e.
        when rig-run last wrote it. running/ and queue/ are never touched."""
        now = time.time() if now is None else now
        n = 0
        for base in (self.done, self.failed):
            for glob in TRACE_GLOBS:
                for p in base.glob("*/" + glob):
                    try:
                        if p.is_file() and not p.is_symlink() and now - p.stat().st_mtime > max_age_s:
                            p.unlink()
                            n += 1
                    except OSError:
                        continue
        return n

    def cancel_queued(self, job_id: str, note: str) -> pathlib.Path:
        src = self.queue / job_id
        if not src.is_dir():
            raise SpoolError(f"{job_id} is not queued (claimed meanwhile? run cancel again)")
        dst = self.failed / job_id
        try:
            (src / ERROR_FILE).write_text(f"canceled: {note}\n")
            os.rename(src, dst)
        except FileNotFoundError:
            raise SpoolError(f"{job_id} was claimed while canceling; run cancel again") from None
        return dst

    def request_cancel(self, job_id: str, note: str) -> None:
        info = self.find(job_id)
        if info is None or info.state != "running":
            raise SpoolError(f"{job_id} is not running")
        (info.path / CANCEL_FILE).write_text(note + "\n")

    def cancel_requested(self, job_dir: pathlib.Path) -> str | None:
        p = job_dir / CANCEL_FILE
        return p.read_text().strip() if p.exists() else None

    def measuring_age(self, job_dir: pathlib.Path, now: float | None = None) -> float | None:
        """Seconds since rig-run started measuring, from the mtime of
        results/.measuring; None while there is no such regular file. Wall clock
        on both sides, so rigd needs no clock shared with the rig-run process."""
        now = time.time() if now is None else now
        try:
            st = os.lstat(job_dir / MEASURING_MARKER)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):          # a symlink or directory is no marker
            return None
        return now - st.st_mtime
