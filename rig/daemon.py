"""rigd: consumes the queue, one job per rig, no database (spec §5)."""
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
from .manifest import ManifestError, load_manifest
from .notify import Notifier
from .registry import Registry, RegistryError, load_registry
from .spool import Spool, SpoolError

STDOUT_LOG = "rigd-stdout.log"


@dataclasses.dataclass
class Running:
    job_id: str
    rig_id: str
    proc: subprocess.Popen
    deadline: float
    job_dir: pathlib.Path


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
        entry = self.registry.get(rig_id)
        try:
            self.backend_for(entry).force_off(entry)
        except Exception as e:                    # noqa: BLE001
            self.log.error("%s: force_off failed: %s", rig_id, e)

    def _kill(self, r: Running) -> None:
        try:
            os.killpg(r.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            r.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.log.error("%s: child %d did not die", r.rig_id, r.proc.pid)

    def _record_failure(self, rig_id: str, job_id: str, error: str | None) -> None:
        """Streak bookkeeping for every way a job can fail, spawn included."""
        self.log.warning("%s: %s failed: %s", rig_id, job_id, error)
        n = self.fail_streak[rig_id] = self.fail_streak.get(rig_id, 0) + 1
        if n >= self.cfg.fail_streak:
            # default key: an hourly debounce is what we want for a standing streak.
            self.notifier.fire("failures", rig_id,
                               f"{n} consecutive failed jobs, last: {job_id}: {error}")

    def _finish(self, r: Running, ok: bool, error: str | None) -> None:
        self._off(r.rig_id)                       # DUT unpowered between jobs, always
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
            return
        self._record_failure(r.rig_id, r.job_id, error)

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
                continue
            self._finish(r, rc == 0, None if rc == 0 else f"rig-run exit {rc}")

    def _watchdog(self, now: float) -> None:
        for r in list(self.running.values()):
            note = self.spool.cancel_requested(r.job_dir)
            if note is not None:
                self._kill(r)
                self._finish(r, False, f"canceled: {note}")
            elif now > r.deadline:
                self._kill(r)
                self._finish(r, False, "watchdog: timeout_s exceeded")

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

    def _spawn(self, rig_id: str, job_id: str, timeout: int, now: float) -> bool:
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
            self._record_failure(rig_id, job_id, error)   # a broken rig_run must get noticed
            return True
        self.running[rig_id] = Running(job_id, rig_id, proc, now + timeout, job_dir)
        self.log.info("%s: started %s (pid %d, timeout %ds)", rig_id, job_id, proc.pid, timeout)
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
                self._spawn(rig_id, info.job_id, m.timeout_s, now)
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
        for r in list(self.running.values()):
            self._kill(r)
            self._finish(r, False, f"rigd stopped ({reason}); resubmit")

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
