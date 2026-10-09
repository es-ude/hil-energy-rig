"""rigd: consumes the queue, one job per rig, no database (spec §5).

Stopping a job (cancel, watchdog, shutdown) is two-phase and never blocks a tick
(spec 2026-10-09 §5.3): SIGTERM to the process group now, SIGKILL on a later tick
once TERM_GRACE_S passed (and again on every tick until the child is gone), and
_finish only after the child has been reaped. Every job end runs in one order:
force_off, then spool.finish, then the failure-streak notification.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import logging
import math
import os
import pathlib
import signal
import subprocess
import sys
import time

from . import __version__
from .backends import get_backend
from .config import Config, ConfigError, load_config
from .logging_setup import file_logger
from .manifest import Manifest, ManifestError, load_manifest
from .notify import Notifier
from .registry import Registry, RegistryError, load_registry
from .spool import Spool, SpoolError

STDOUT_LOG = "rigd-stdout.log"
TERM_GRACE_S = 5          # SIGTERM -> SIGKILL; rig-run's cleanup (power off, meta) fits easily
KILL_WAIT_S = 5           # SIGKILL -> reaped: shutdown waits this long, ticks log after it
# Watchdog (spec §5.4), the last resort: rig-run enforces timeout_s and max_duration_s
# itself, where the data is saved. Stage 1 until results/.measuring exists:
#   spawn + timeout_s + START_GRACE_S
# stage 2 from the measurement start (drain, cleanup and analysis grow with the span):
#   measuring + max_duration_s + POST_BASE_S + POST_FACTOR * max_duration_s
START_GRACE_S = 60
POST_BASE_S = 120
POST_FACTOR = 0.25
# deploy/systemd/rigd.service TimeoutStopSec=60 has to cover shutdown() up to the point
# where every rig is off and every reaped job is filed: one shared TERM_GRACE_S (5) +
# KILL_WAIT_S (5) + force_off per rig, serially (PPK2 open + output off, <= 10 s each,
# 4 rigs: 40) = 50 s, plus 10 s margin (the spool moves are renames). Change both
# together. The failure-streak notifications come after all of that and are NOT in the
# formula: if a slow hook (Notifier allows 60 s) runs into systemd's SIGKILL, only the
# message is lost, never a power-off.


@dataclasses.dataclass
class Running:
    job_id: str
    rig_id: str
    proc: subprocess.Popen
    job_dir: pathlib.Path
    spawned_at: float                       # rigd's monotonic clock, as every time below
    timeout_s: int                          # from the manifest, read at claim time
    max_duration_s: float
    measuring_since: float | None = None    # from results/.measuring, see measuring_start()
    term_sent_at: float | None = None
    stop_reason: str | None = None          # stored with the SIGTERM, reported by _finish
    kill_sent_at: float | None = None       # the first SIGKILL; later ones are not recorded
    kill_logged: bool = False

    def deadline(self) -> float:
        """Stage 1 until rig-run reports measuring, stage 2 after (spec §5.4)."""
        if self.measuring_since is None:
            return self.spawned_at + self.timeout_s + START_GRACE_S
        return (self.measuring_since + self.max_duration_s
                + POST_BASE_S + POST_FACTOR * self.max_duration_s)


def measuring_start(now: float, spawned_at: float, age_s: float) -> float:
    """rigd-monotonic time of the measurement start, from the marker's age.

    The marker's mtime is wall clock, rigd's deadlines are monotonic: convert via the
    age, clamped to [0, now - spawned_at]. A wall-clock step (NTP) can then neither
    date the start before the spawn nor into the future."""
    return now - min(max(age_s, 0.0), max(now - spawned_at, 0.0))


class Daemon:
    def __init__(self, cfg: Config, registry: Registry, spool: Spool, log: logging.Logger,
                 backend_for=get_backend, notifier: Notifier | None = None):
        self.cfg, self.registry, self.spool, self.log = cfg, registry, spool, log
        self.backend_for = backend_for
        self.notifier = notifier or Notifier(cfg.notify_hook, log)
        self.running: dict[str, Running] = {}
        self.unhealthy: dict[str, float] = {}
        self.fail_streak: dict[str, int] = {}
        self._last_sweep = -math.inf
        self._transitions = 0
        self._stop = False

    # -- helpers -----------------------------------------------------------

    def _off(self, rig_id: str) -> None:
        # Its own try per rig: one PPK2 that fails to open must not keep the others on.
        # Bounded by the backend (PPK2 open + output off, <= 10 s, see TimeoutStopSec).
        entry = self.registry.get(rig_id)
        try:
            self.backend_for(entry).force_off(entry)
        except Exception as e:                    # noqa: BLE001
            self.log.error("%s: force_off failed: %s", rig_id, e)

    def _signal(self, r: Running, sig: int) -> None:
        # The group, not the pid: openocd and anything else rig-run started goes too.
        # Only while the leader is unreaped, which keeps its pid (= pgid) from reuse;
        # poll() reaps an exited leader, and _reap finishes the job on the next tick.
        if r.proc.poll() is not None:
            return
        try:
            os.killpg(r.proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            # Exited between poll() and killpg; macOS answers EPERM, not ESRCH,
            # for a group whose only member is a zombie.
            pass

    def _stop_job(self, r: Running, reason: str, now: float) -> None:
        """Phase 1: SIGTERM and return. The first reason wins: a job canceled by its
        user stays 'canceled' even if the watchdog or a shutdown comes along later."""
        if r.term_sent_at is not None:
            return
        self.log.warning("%s: stopping %s: %s", r.rig_id, r.job_id, reason)
        r.term_sent_at, r.stop_reason = now, reason
        self._signal(r, signal.SIGTERM)

    def _escalate(self, r: Running, now: float) -> None:
        """Phase 2, on later ticks: SIGKILL once the grace is over, then again on every
        tick until the child is reaped (_reap files the job then). Never waits."""
        if r.kill_sent_at is None:
            if now - r.term_sent_at < TERM_GRACE_S:
                return
            self.log.warning("%s: %s ignored SIGTERM for %.1f s; SIGKILL",
                             r.rig_id, r.job_id, now - r.term_sent_at)
            r.kill_sent_at = now
        elif not r.kill_logged and now - r.kill_sent_at >= KILL_WAIT_S:
            # Uninterruptible sleep on a hung USB device: the job stays in running/ and
            # the rig occupied until the child is gone; that needs a human, so say it
            # once, loudly. SIGKILL is pending already, resending it is harmless.
            self.log.error("%s: child %d of %s did not die after SIGKILL; retrying every"
                           " tick, the rig stays occupied", r.rig_id, r.proc.pid, r.job_id)
            r.kill_logged = True
        self._signal(r, signal.SIGKILL)

    @staticmethod
    def _outcome(r: Running, rc: int) -> tuple[bool, str | None]:
        """(ok, error) of a reaped job: stopped by us means failed, whatever rc says."""
        if r.stop_reason is not None:
            return False, r.stop_reason
        return rc == 0, None if rc == 0 else f"rig-run exit {rc}"

    def _record_failure(self, rig_id: str, job_id: str, error: str | None) -> str | None:
        """Streak bookkeeping for every way a job can fail, spawn included. Returns the
        text of a due 'failures' notification; the caller fires it via _notify_streak
        once the rig is off and the job is filed, never before."""
        self.log.warning("%s: %s failed: %s", rig_id, job_id, error)
        n = self.fail_streak[rig_id] = self.fail_streak.get(rig_id, 0) + 1
        if n >= self.cfg.fail_streak:
            return f"{n} consecutive failed jobs, last: {job_id}: {error}"
        return None

    def _notify_streak(self, rig_id: str, text: str | None) -> None:
        if text is not None:
            # default key: an hourly debounce is what we want for a standing streak.
            self.notifier.fire("failures", rig_id, text)

    def _file(self, r: Running, ok: bool, error: str | None) -> str | None:
        """Move the job out of running/, free the rig, keep the streak. No power-off,
        no notification: the callers order those (see _finish and shutdown)."""
        try:
            self.spool.finish(r.rig_id, r.job_id, ok, error)
        except (SpoolError, OSError, ValueError) as e:
            # Whatever went wrong with the job's files: the rig must be freed, or the
            # slot stays occupied and tick() raises on every poll from here on.
            self.log.error("finish %s: %s", r.job_id, e)
        finally:
            self.running.pop(r.rig_id, None)
        if ok:
            self.fail_streak[r.rig_id] = 0
            self.log.info("%s: %s done", r.rig_id, r.job_id)
            return None
        return self._record_failure(r.rig_id, r.job_id, error)

    def _finish(self, r: Running, ok: bool, error: str | None) -> None:
        """One reaped job on a normal tick: power off, file it, then notify -- a slow
        notify hook may hold up this tick, but never the power-off or the spool move."""
        self._off(r.rig_id)                       # DUT unpowered between jobs, always
        self._notify_streak(r.rig_id, self._file(r, ok, error))

    # -- startup -----------------------------------------------------------

    def recover(self) -> None:
        """Anything in running/ at startup is dead by definition."""
        for info in self.spool.running_jobs():
            self.log.warning("recover: %s on %s -> failed", info.job_id, info.rig_id)
            try:
                if info.rig_id in self.registry.rigs:
                    self._off(info.rig_id)
                self.spool.finish(info.rig_id, info.job_id, ok=False,
                                  error="rigd restart during run; resubmit")
            except (SpoolError, OSError, ValueError) as e:
                # One unreadable job.toml (crash between write_job and rename) must not
                # abort startup: the remaining stale rigs would stay powered forever.
                self.log.error("recover: %s on %s failed: %s", info.job_id, info.rig_id, e)

    def health_sweep(self, now: float | None = None) -> None:
        """Health at daemon start and every health_retry_s, not only before a claim
        (spec §3): a PPK2 unplugged while the queue is empty must be noticed too."""
        now = time.monotonic() if now is None else now
        self._last_sweep = now
        for rig_id in sorted(self.registry.rigs):
            if rig_id in self.running:
                continue          # health() opens the PPK2; never touch a rig mid-run
            self._healthy(rig_id, now)
        self._prune_traces()

    def _prune_traces(self) -> None:
        """Retention rides on the health sweep: same cadence, same 'nothing
        else to do' moment, no extra timer to deploy."""
        days = self.cfg.trace_retention_days
        if days <= 0:
            return
        try:
            n = self.spool.prune_traces(days * 86400)
        except OSError as e:
            self.log.error("trace retention sweep failed: %s", e)
            return
        if n:
            self.log.info("retention: removed %d raw traces older than %g days", n, days)

    # -- one iteration -----------------------------------------------------

    def _reap(self) -> None:
        for r in list(self.running.values()):
            rc = r.proc.poll()
            if rc is None:
                continue                          # alive (or wedged): stays in running/
            self._finish(r, *self._outcome(r, rc))

    def _watchdog_reason(self, r: Running) -> str:
        if r.measuring_since is None:
            return (f"watchdog: no measurement start within timeout_s={r.timeout_s}"
                    f" + {START_GRACE_S} s")
        return (f"watchdog: measurement exceeded max_duration_s={r.max_duration_s:g}"
                f" + {POST_BASE_S + POST_FACTOR * r.max_duration_s:g} s for drain and analysis")

    def _watchdog(self, now: float) -> None:
        for r in list(self.running.values()):
            if r.term_sent_at is not None:
                self._escalate(r, now)
                continue
            note = self.spool.cancel_requested(r.job_dir)
            if note is not None:
                self._stop_job(r, f"canceled: {note}", now)
                continue
            if r.measuring_since is None:
                age = self.spool.measuring_age(r.job_dir)
                if age is not None:
                    r.measuring_since = measuring_start(now, r.spawned_at, age)
                    self.log.info("%s: %s measuring; watchdog stage 2 (%.0f s left)",
                                  r.rig_id, r.job_id, r.deadline() - now)
            if now > r.deadline():
                self._stop_job(r, self._watchdog_reason(r), now)

    def _healthy(self, rig_id: str, now: float) -> bool:
        last = self.unhealthy.get(rig_id)
        if last is not None and now - last < self.cfg.health_retry_s:
            return False
        entry = self.registry.get(rig_id)
        err = self.backend_for(entry).health(entry)
        if err:
            if last is None:
                self.log.error("%s unhealthy: %s", rig_id, err)
                self._notify_transition("unhealthy", rig_id, err)
            self.unhealthy[rig_id] = now
            return False
        if last is not None:
            self.log.info("%s healthy again", rig_id)
            self._notify_transition("healthy", rig_id, "rig is back")
            del self.unhealthy[rig_id]
        return True

    def _notify_transition(self, event: str, rig_id: str, text: str) -> None:
        """Notifier debounces per event:rig for an hour, which would swallow a second
        healthy->unhealthy flip. A transition is news every time, so key it with a
        counter (bounded growth, unlike a timestamp) instead of the default key."""
        self._transitions += 1
        self.notifier.fire(event, rig_id, text, key=f"{event}:{rig_id}:{self._transitions}")

    def _spawn(self, rig_id: str, job_id: str, m: Manifest, now: float) -> bool:
        """Claim + start rig-run. False if the job vanished (canceled meanwhile)."""
        entry = self.registry.get(rig_id)
        try:
            job_dir = self.spool.claim(job_id, rig_id, entry.wiring)
        except SpoolError as e:
            self.log.info("%s: %s not claimed: %s", rig_id, job_id, e)
            if (self.spool.queue / job_id).is_dir():
                # Still queued, so this was no lost rename race against rigctl cancel:
                # the job itself is broken and would be retried forever, blocking the rig.
                self.log.error("%s: %s is unclaimable: %s", rig_id, job_id, e)
                with contextlib.suppress(SpoolError):
                    self.spool.cancel_queued(job_id, f"claim failed: {e}")
            return False
        cmd = list(self.cfg.rig_run) + ["--rig", rig_id, "--registry",
                                        str(self.cfg.registry), str(job_dir)]
        env = dict(os.environ, RIG_ID=rig_id, RIG_REGISTRY=str(self.cfg.registry))
        try:
            with open(job_dir / STDOUT_LOG, "ab") as out:
                proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT,
                                        env=env, start_new_session=True, cwd=job_dir)
        except OSError as e:                      # a claimed job must never sit in running/ untracked
            self.log.error("%s: cannot start rig-run for %s: %s", rig_id, job_id, e)
            error = f"cannot start rig-run: {e}"
            try:
                self.spool.finish(rig_id, job_id, ok=False, error=error)
            except SpoolError as se:
                self.log.error("finish %s: %s", job_id, se)
            # a broken rig_run must get noticed; filed first, then the notification
            self._notify_streak(rig_id, self._record_failure(rig_id, job_id, error))
            return True
        self.running[rig_id] = Running(job_id, rig_id, proc, job_dir, spawned_at=now,
                                       timeout_s=m.timeout_s, max_duration_s=m.max_duration_s)
        self.log.info("%s: started %s (pid %d, timeout_s %d, max_duration_s %g)",
                      rig_id, job_id, proc.pid, m.timeout_s, m.max_duration_s)
        return True

    def _claim(self, now: float) -> None:
        queued = self.spool.queued()
        if not queued:
            return
        manifests = {}
        for info in list(queued):
            try:
                manifests[info.job_id] = load_manifest(info.path)
            except ManifestError as e:            # edited after submit: fail it, do not skip forever
                self.log.warning("%s: invalid manifest: %s", info.job_id, e)
                with contextlib.suppress(SpoolError):
                    self.spool.cancel_queued(info.job_id, f"invalid manifest: {e}")
                queued.remove(info)
        for rig_id in sorted(self.registry.rigs):
            if rig_id in self.running:
                continue
            entry = self.registry.get(rig_id)
            for info in list(queued):
                m = manifests[info.job_id]
                if m.dut != entry.dut or (m.rig_id and m.rig_id != rig_id):
                    continue
                if not self._healthy(rig_id, now):
                    break
                self._spawn(rig_id, info.job_id, m, now)
                queued.remove(info)
                break

    def tick(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._reap()
        self._watchdog(now)
        if now - self._last_sweep >= self.cfg.health_retry_s:
            self.health_sweep(now)
        self._claim(now)

    # -- lifecycle ---------------------------------------------------------

    def shutdown(self, reason: str) -> None:
        """Bounded part first, best-effort part last (TimeoutStopSec, see the constants):
        1. SIGTERM to every job still alive, ONE shared TERM_GRACE_S, SIGKILL to the
           survivors, ONE shared KILL_WAIT_S for reaping them;
        2. force_off every rig that had a job, each in its own try (_off), also for a
           child that survived SIGKILL: the DUT must not stay powered;
        3. file each reaped job (failed, with its stored reason; a job that had exited
           before by itself keeps its rc). A child that survived SIGKILL is NOT filed:
           its job stays in running/ and recover() fails it at the next start;
        4. only then the failure-streak notifications."""
        now = time.monotonic()
        jobs = list(self.running.values())
        for r in jobs:
            if r.proc.poll() is None:              # one that exited already keeps its rc
                self._stop_job(r, f"rigd stopped ({reason}); resubmit", now)
        t_end = now + TERM_GRACE_S
        while any(r.proc.poll() is None for r in jobs) and time.monotonic() < t_end:
            time.sleep(0.05)
        for r in jobs:
            if r.proc.poll() is None:
                self.log.warning("%s: %s ignored SIGTERM; SIGKILL", r.rig_id, r.job_id)
                self._signal(r, signal.SIGKILL)
        t_end = time.monotonic() + KILL_WAIT_S
        reaped = []
        for r in jobs:
            try:
                rc = r.proc.wait(timeout=max(0.0, t_end - time.monotonic()))
            except subprocess.TimeoutExpired:
                # rigd exits anyway; systemd's final SIGKILL (KillMode=mixed) is next.
                self.log.error("%s: child %d of %s did not die after SIGKILL; %s stays in"
                               " running/, recover() fails it at the next start",
                               r.rig_id, r.proc.pid, r.job_id, r.job_id)
                continue
            reaped.append((r, rc))
        for r in jobs:
            self._off(r.rig_id)
        due = [(r.rig_id, self._file(r, *self._outcome(r, rc))) for r, rc in reaped]
        self.running.clear()                       # wedged ones too: rigd is going away
        for rig_id, text in due:
            self._notify_streak(rig_id, text)

    def run(self) -> None:
        def stop(signum, frame):
            self._stop = True
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        self.recover()
        self.health_sweep()
        self.log.info("rigd v%s up: %d rigs, spool %s", __version__, len(self.registry.rigs), self.spool.root)
        while not self._stop:
            try:
                self.tick()
            except Exception:                    # noqa: BLE001 - keep the loop alive
                self.log.exception("tick failed")
            time.sleep(self.cfg.poll_s)
        self.shutdown("signal")


def _setup_log(path: pathlib.Path) -> logging.Logger:
    return file_logger("rigd", path)             # console + one file, no root propagation


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rigd")
    ap.add_argument("--config", type=pathlib.Path, default=None)
    ap.add_argument("--once", action="store_true",
                    help="recover stale jobs + health check, then exit")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
        registry = load_registry(cfg.registry)
    except (ConfigError, RegistryError) as e:
        print(str(e), file=sys.stderr)
        return 2
    spool = Spool(cfg.spool)
    spool.ensure_layout()
    d = Daemon(cfg, registry, spool, _setup_log(cfg.log))
    if args.once:
        d.recover()          # never claims: an --once tick would orphan the child it spawned
        d.health_sweep()
        return 0
    d.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
