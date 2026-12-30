"""rig-run: (rig-id, job-dir) -> measurement -> results/ (spec §5).

Knows nothing about the queue. Hand-invocable:
    uv run rig-run --rig rig-a --registry /srv/rig/registry/rigs.toml <job-dir>

One thread runs the job. The UART reader and the PPK2 fetch thread only fill
queues; every wait -- settle, openocd, boot-off pause, waiting for start and
end -- goes through Job._wait/_pump, which polls meter and UART every POLL_S,
feeds the Session (rig/session.py) and checks cancel and stall. SIGTERM and
SIGINT only set the cancel event; _pump raises Canceled at the next safe point.

Exit codes: 0 span ended by `end` or max_duration_s, 1 any error, 3 device
not found, 130 canceled (SIGTERM/SIGINT/cancel request).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import logging
import os
import pathlib
import shutil
import signal
import sys
import threading
import time
from collections.abc import Callable

from . import __version__, results
from .backends import Backend, get_backend
from .channels import analyze_trace, write_channels_csv
from .devices import DeviceNotFound
from .elf import elf_arch
from .flash import OPENOCD_MAX_S, FlashTimeout
from .logging_setup import file_logger
from .manifest import elf_path, load_manifest
from .registry import RigEntry, load_registry
from .results import UartCsv, iso_ms
# RunError, Canceled and check_spec live in session.py (the state machine
# raises them) and are re-exported here: rig.run.RunError is the public name.
from .session import (BOOT_BANNER_S, DONE, DRAIN, MAX_EVENTS_IN_META,  # noqa: F401
                      MEASURING, WAIT, Canceled, RunError, Session, check_spec,
                      no_start_message)
from .signals import N_SIGNALS, SAMPLE_RATE_HZ, VDD_V, signal_name
from .spool import MEASURING_MARKER, read_job
from .trace import TraceWriter, open_trace
from .uart import CONTROL_START

POLL_S = 0.02             # pump cadence
MAX_POLL_GAP_S = 0.5      # longest gap between meter polls after meter.start()
SETTLE_S = 1.0            # power-on -> SWD; shorter fails with 'multidrop' errors
PRE_START_S = 2.0         # meter data kept before the start cut
CUT_WAIT_S = 1.0          # bound for a pending end cut (and an unmapped start)
TAIL_S = 0.3              # UART after the end cut, logged as phase 'post'
STALL_S = 1.0             # no new samples this long = meter stall
MAX_OVERRUN_S = 2.0       # wall-clock backstop beyond max_duration_s
SYNC_WINDOW_S = 2.0       # offset estimator window around an event (§6)
BOOT_OFF_S = 0.2          # boot mode: off time of the power cycle
TRACE_BYTES_PER_SAMPLE = 5            # float32 current + uint8 bits
DISK_MARGIN = 1.1
DISK_RESERVE_B = 100_000_000
DEFAULT_REGISTRY = "/srv/rig/registry/rigs.toml"
if os.environ.get("RIG_RUN_FAST"):    # tests only: skip the hardware settle wait
    SETTLE_S = 0.0
_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def _now() -> str:
    return dt.datetime.now().replace(microsecond=0).isoformat()


def _set_handlers(handler) -> dict:
    """signal.signal works in the main thread only; run_job in a test thread
    simply runs without handlers (rigd signals the process, not a thread)."""
    if threading.current_thread() is not threading.main_thread():
        return {}
    return {sig: signal.signal(sig, handler) for sig in _STOP_SIGNALS}


def _restore_handlers(old: dict) -> None:
    for sig, handler in old.items():
        signal.signal(sig, signal.SIG_DFL if handler is None else handler)


def install_cancel_handlers(cancel: threading.Event) -> dict:
    """SIGTERM/SIGINT only set `cancel`: no exception from inside a handler;
    the pump raises Canceled at a safe point (spec §5.3)."""
    return _set_handlers(lambda signum, frame: cancel.set())


class Job:
    """One rig-run: preflight, setup, WAIT_START, MEASURING, DRAIN/POST,
    cleanup. The attributes hold what cleanup needs on every exit path."""

    def __init__(self, entry: RigEntry, job_dir: pathlib.Path, backend: Backend,
                 log: logging.Logger, cancel: threading.Event):
        self.entry, self.backend, self.log, self.cancel = entry, backend, log, cancel
        self.job_dir = pathlib.Path(job_dir)
        self.res = self.job_dir / "results"
        self.t0 = time.monotonic()                  # base of timeout_s (§5.1)
        self.deadline = float("inf")
        self.manifest = None
        self.elf: pathlib.Path | None = None
        self.meta: dict = {}
        self.setup_s: dict[str, float] = {}
        self.csv: UartCsv | None = None
        self.session: Session | None = None
        self.meter = self.uart = None
        self.meter_started = self.uart_started = False
        # One stack per device: cleanup leaves the meter's (output off) before
        # it joins the UART reader (§5.3 step 1).
        self._meter_ctx = contextlib.ExitStack()
        self._uart_ctx = contextlib.ExitStack()
        self._marked = False
        self._last_poll = self._last_data = 0.0
        self.error: BaseException | None = None
        self.analysis_failed = False
        self.cleanup_errors: list[str] = []

    def run(self) -> None:
        if self.res.is_symlink():
            raise RunError("results/ is a symlink; refusing to write through it")
        self.res.mkdir(exist_ok=True)
        self.meta = self._base_meta()
        self.csv = UartCsv(self.res / "uart.csv")
        try:
            self._preflight()
            self._measure()
        except BaseException as e:      # noqa: BLE001 - cleanup runs on every path
            self.error = e
        self._cleanup()
        if self.error is not None:
            raise self.error

    # -- 1. preflight -------------------------------------------------------

    def _base_meta(self) -> dict:
        e = self.entry
        try:                                    # ValueError: broken job.toml (TOMLDecodeError)
            job_id = read_job(self.job_dir).get("job_id")
        except (OSError, ValueError):
            job_id = None
        meta = {"job_id": job_id, "rig_id": e.rig_id, "dut": e.dut, "wiring": e.wiring,
                "probe_serial": e.probe_serial, "ppk2_serial": e.ppk2_serial,
                "backend": self.backend.name, "rigd_version": __version__,
                "sample_rate_hz": SAMPLE_RATE_HZ, "vdd_v": VDD_V, "started": _now()}
        if e.logic_map:                         # wiring at the time of the job
            meta["logic_map"] = dict(e.logic_map)
        try:
            from importlib.metadata import version
            meta["ppk2_api_version"] = version("ppk2-api")
        except Exception:                       # noqa: BLE001 - fake backends need none
            pass
        return meta

    def _preflight(self) -> None:
        m = self.manifest = load_manifest(self.job_dir)
        self.meta.update(elf=m.elf, git_sha=m.git_sha, config_id=m.config_id,
                         start_mode=m.start, max_duration_s=m.max_duration_s,
                         timeout_s=m.timeout_s)
        if m.rig_id and m.rig_id != self.entry.rig_id:
            raise RunError(f"job pinned to {m.rig_id}, running on {self.entry.rig_id}")
        if m.dut != self.entry.dut:
            raise RunError(f"job wants {m.dut}, rig {self.entry.rig_id} is {self.entry.dut}")
        self.elf = elf_path(self.job_dir, m)
        self.meta["arch"] = elf_arch(self.elf)
        self.deadline = self.t0 + m.timeout_s
        err = self.backend.health(self.entry)
        if err:
            raise RunError(f"preflight: {err}")
        need = (m.max_duration_s * SAMPLE_RATE_HZ * TRACE_BYTES_PER_SAMPLE * DISK_MARGIN
                + DISK_RESERVE_B)
        free = shutil.disk_usage(self.res).free
        if free < need:
            raise RunError(f"preflight: not enough free disk space for max_duration_s="
                           f"{m.max_duration_s:g}: {free / 1e6:.0f} MB free, "
                           f"{need / 1e6:.0f} MB needed on {self.res}")
        self.session = Session(m, self.entry, self.csv, self.log, lambda: TraceWriter(self.res),
                               pre_start_s=PRE_START_S, sync_window_s=SYNC_WINDOW_S,
                               deadline=self.deadline, boot_banner_s=BOOT_BANNER_S)
        if self.cancel.is_set():
            raise Canceled("canceled before the rig was powered")

    # -- 2.-6. devices, flash, start, span, tail --------------------------

    def _measure(self) -> None:
        m, s = self.manifest, self.session
        self.meter = self._meter_ctx.enter_context(self.backend.meter(self.entry))
        self.uart = self._uart_ctx.enter_context(self.backend.uart(self.entry))
        self.meter.power_off()
        self.uart.drain()                       # stale CDC bytes, before the reader runs
        self.uart.start()                       # the one reader of this job
        self.uart_started = True
        self.meter.start()
        self.meter_started = True
        self._last_poll = self._last_data = time.monotonic()
        self.log.info("power on, settle %.1f s", SETTLE_S)
        self.meter.power_on()
        self._timed("settle", lambda: self._wait(time.monotonic() + SETTLE_S))
        self._check_deadline("settle")
        flasher = self.backend.flasher(self.entry)
        chip = self._timed("detect", lambda: self._openocd(
            "detect", lambda budget: flasher.detect(budget_s=budget, pump=self._pump)))
        if chip != self.entry.dut:
            raise RunError(f"detected chip {chip}, registry says {self.entry.rig_id} "
                           f"is {self.entry.dut}")
        s.t_flash = time.monotonic()            # openocd halts the old core first (§4.3)
        self._timed("flash", lambda: self._openocd(
            "flash", lambda budget: flasher.program(self.elf, budget_s=budget, pump=self._pump)))
        self.log.info("flashed %s", self.elf.name)
        self._timed("wait_start", self._boot_start if m.start == "boot" else self._wait_start)
        self._measuring()
        self._tail()
        self.meter_started = False
        self.meter.stop()                       # discards undelivered data: only now

    def _timed(self, name: str, fn):
        t = time.monotonic()
        try:
            return fn()
        finally:
            self.setup_s[name] = round(time.monotonic() - t, 3)

    def _check_deadline(self, step: str) -> None:
        if time.monotonic() >= self.deadline:
            raise RunError(f"timeout_s={self.manifest.timeout_s} exhausted during {step}")

    def _openocd(self, step: str, call):
        """One openocd step under min(OPENOCD_MAX_S, what timeout_s has left)."""
        self._check_deadline(step)
        left = self.deadline - time.monotonic()
        try:
            return call(min(OPENOCD_MAX_S, left))
        except FlashTimeout as e:
            if left <= OPENOCD_MAX_S:          # timeout_s was the binding limit
                raise RunError(f"timeout_s={self.manifest.timeout_s} exhausted during "
                               f"{e.step}, attempt {e.attempt}/{e.attempts}") from e
            raise

    def _wait(self, until: float, done: Callable[[], bool] | None = None) -> bool:
        """Pump until done() or monotonic `until`; True if done() became true."""
        while True:
            self._pump()
            if done is not None and done():
                return True
            left = until - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(POLL_S, left))

    def _pump(self) -> None:
        """One poll of meter and UART into the session (§5). Raises Canceled
        or RunError (stall, protocol) at this safe point."""
        s = self.session
        now = time.monotonic()
        if self.meter_started:
            if now - self._last_poll > MAX_POLL_GAP_S:
                self.log.warning("meter not polled for %.2f s", now - self._last_poll)
            blocks = self.meter.poll()          # raises if the fetch thread died
            self._last_poll = now
            if any(len(b.current_uA) for b in blocks):
                self._last_data = now
            s.add_blocks(blocks)
        lines = self.uart.poll() if self.uart_started else []
        for i, line in enumerate(lines):        # strictly in arrival order (§4.3)
            try:
                s.handle_line(line)
            except BaseException:
                s.closed = True                 # the rest of this read is only logged
                for rest in lines[i + 1:]:
                    s.handle_line(rest)
                raise
        s.resolve(now, CUT_WAIT_S)
        self.csv.flush()
        if s.state != WAIT and not self._marked:
            self._mark_measuring()
        if self.cancel.is_set():
            raise Canceled("canceled by SIGTERM/SIGINT or cancel request")
        # Not in DRAIN: the pending end cut is bounded by CUT_WAIT_S (clamp and
        # record end_cut_clamped_ms, §5.1 step 6), not by the stall check.
        if (self.meter_started and s.state not in (DRAIN, DONE)
                and now - self._last_data > STALL_S):
            raise RunError(f"meter stalled: no new samples for {now - self._last_data:.1f} s "
                           f"(STALL_S={STALL_S:g})")

    def _mark_measuring(self) -> None:
        """Provisional meta first, then the marker rigd's watchdog keys on
        (§5.4). rig-run never removes it: until rigd has reaped this process,
        a missing marker would put rigd back on the pre-measurement deadline.
        Spool.finish removes it when the job leaves running/."""
        self._marked = True
        self._write_meta(provisional=True)
        t = self.session.t_start
        results.write_meta(self.job_dir / MEASURING_MARKER, {
            "t_mono": t, "t_wall": iso_ms(t + time.time() - time.monotonic()),
            "max_duration_s": self.manifest.max_duration_s})

    def _wait_start(self) -> None:
        self.log.info("waiting for %s (timeout_s=%d)", CONTROL_START, self.manifest.timeout_s)
        s = self.session
        if self._wait(self.deadline, lambda: s.state != WAIT):
            return
        # The start's stamp decides (§4.3): one last poll for a start stamped
        # <= deadline that still sat in the reader's queue. A later stamp
        # raises the same message inside the session ('ignored:after timeout').
        self._pump()
        if s.state == WAIT:
            raise RunError(no_start_message(self.manifest))

    def _boot_start(self) -> None:
        """Pre-check the unmeasured post-flash run, then power-cycle: the
        measurement starts at power-on (cold boot, §5.2)."""
        if not self._wait(self.deadline, lambda: self.session.banner_ok):
            raise RunError(f"boot mode: no valid banner from the flashed image within "
                           f"timeout_s={self.manifest.timeout_s}")
        self.meter.power_off()
        self._wait(time.monotonic() + BOOT_OFF_S)
        self._check_deadline("boot power cycle")
        self.session.prepare_writer()           # trace files now: no file I/O after t_on
        t_on = time.monotonic()
        self.session.begin_at(t_on)             # refuses a t_on after the deadline
        self.meter.power_on()
        self.log.info("power cycled: measurement starts at power-on")

    def _boot_banner_error(self, detail: str = "") -> RunError:
        return RunError(f"boot mode: no valid banner within BOOT_BANNER_S={BOOT_BANNER_S:g} s "
                        f"after power-on{detail}")

    def _tail(self) -> None:
        """UART after the end cut (phase 'post') for TAIL_S. Boot mode: if the
        span ended before the measured banner validated, keep reading until
        t_on + BOOT_BANNER_S at most; still no valid banner -> the job fails,
        end_reason stays the span's (§5.2)."""
        s = self.session
        until = time.monotonic() + TAIL_S
        if self.manifest.start == "boot" and not s.measured_banner_ok:
            if not self._wait(s.t_on + BOOT_BANNER_S, lambda: s.measured_banner_ok):
                raise self._boot_banner_error(f" (the span ended by {s.end_reason} first)")
        self._wait(until)

    def _measuring(self) -> None:
        s, m = self.session, self.manifest
        backstop = s.t_start + m.max_duration_s + MAX_OVERRUN_S
        while s.state != DONE:
            self._pump()
            now = time.monotonic()
            # Backstop only once the start cut is mapped: before that the
            # session's own CUT_WAIT_S bound (no meter data) applies.
            if s.state == MEASURING and s.start_sample is not None and now >= backstop:
                s.end_by_wall_clock()
            elif (m.start == "boot" and s.state != DONE and not s.measured_banner_ok
                  and now >= s.t_on + BOOT_BANNER_S):
                raise self._boot_banner_error()
            if s.state != DONE:
                time.sleep(POLL_S)

    # -- cleanup (§5.3) -----------------------------------------------------

    def _cleanup(self) -> None:
        """Devices off and closed before any slow I/O, then trace, uart.csv,
        analysis (success only), meta. The DUT output goes off first; joining
        the UART reader (up to its join timeout) comes after. Each step on its
        own; the first exception overall is the job's error, cleanup failures
        go to meta."""
        old = _set_handlers(signal.SIG_IGN)     # a second signal must not cut power-off or meta
        try:
            self._cleanup_step("meter", self._stop_meter)
            self._cleanup_step("meter close", self._meter_ctx.close)   # output off, port closed
            self._cleanup_step("uart", self._stop_uart)               # joins the reader thread
            self._cleanup_step("uart close", self._uart_ctx.close)
            if self.session is not None and self.session.writer is not None:
                self._cleanup_step("trace", self.session.writer.close)
            if self.csv is not None:
                self._cleanup_step("uart.csv", self.csv.close)
            if self.error is None:
                self._analyze()
            self._cleanup_step("meta", lambda: self._write_meta(provisional=False))
        finally:
            _restore_handlers(old)

    def _cleanup_step(self, name: str, fn) -> None:
        try:
            fn()
        except Exception as e:                  # noqa: BLE001 - every step must run
            self.log.error("cleanup: %s failed: %s", name, e)
            self.cleanup_errors.append(f"{name}: {e}")
            if self.error is None:
                self.error = e

    def _stop_meter(self) -> None:
        if self.meter_started:
            self.meter_started = False
            self.meter.stop()

    def _stop_uart(self) -> None:
        if not self.uart_started:
            return
        self.uart_started = False
        self.session.closed = True
        for line in self.uart.stop():           # joins the reader thread
            self.session.handle_line(line)

    def _analyze(self) -> None:
        """channels.csv from the finished trace (§8.1). A failure keeps every
        other result and makes the job analysis_error."""
        s = self.session
        try:
            cur, bits, notes = open_trace(self.res)
            rows = analyze_trace(cur, bits, s.spec.signals if s.spec else frozenset())
            write_channels_csv(self.res / "channels.csv", rows)
            total = next(r for r in rows if r["signal"] == "total")
        except Exception as e:                  # noqa: BLE001
            self.log.error("analysis failed: %s", e)
            self.analysis_failed = True
            self.error = RunError(f"analysis failed: {e}")
            return
        results.apply_total_row(self.meta, total)
        if notes:
            self.meta["trace_notes"] = notes
        self.log.info("span analysed: E=%s uJ, I=%s uA",
                      self.meta.get("energy_uJ"), self.meta.get("i_mean_uA"))

    def _spec_meta(self, spec) -> dict:
        signals = {signal_name(n): {"ppk2": f"D{n}", "gpio": self.entry.logic_map.get(f"d{n}"),
                                    "driven": n in spec.signals}
                   for n in range(N_SIGNALS)}
        return {"chip": spec.chip, "sys_clk_khz": spec.sys_clk_khz,
                "dwt_cyccnt": spec.dwt_cyccnt, "firmware": spec.name,
                "config": spec.config, "signals": signals}

    def _outcome(self) -> dict:
        e, s = self.error, self.session
        measured = s.end_reason if s is not None and s.state == DONE else None
        if isinstance(e, Canceled):
            return {"end_reason": "canceled", "job_status": "canceled", "error": str(e)}
        if self.analysis_failed:
            return {"end_reason": measured, "job_status": "analysis_error", "error": str(e)}
        if e is not None:
            return {"end_reason": measured or "error", "job_status": "error",
                    "error": str(e) or type(e).__name__}
        return {"end_reason": measured, "job_status": "ok"}

    def _write_meta(self, provisional: bool) -> None:
        meta = dict(self.meta)
        if self.setup_s:
            meta["setup_s"] = dict(self.setup_s)
        s = self.session
        if s is not None:
            meta.update(s.meta())
            if s.spec is not None:
                meta.update(self._spec_meta(s.spec))
        if provisional:
            meta["end_reason"] = "incomplete"       # what a SIGKILL leaves behind (§5.3)
        else:
            meta.update(self._outcome())
            meta["finished"] = _now()
            if self.cleanup_errors:
                meta["cleanup_errors"] = list(self.cleanup_errors)
        results.write_meta(self.res / "meta.toml", meta)


def run_job(entry: RigEntry, job_dir: pathlib.Path, backend: Backend,
            log: logging.Logger, cancel: threading.Event | None = None) -> None:
    """Measure one job into <job>/results/. Returns when the span ended by
    `end` or max_duration_s; otherwise raises the job's first error (Canceled
    for a cancel) after cleanup wrote meta.toml."""
    Job(entry, job_dir, backend, log,
        cancel if cancel is not None else threading.Event()).run()


def _setup_log(job_dir: pathlib.Path) -> logging.Logger:
    if (job_dir / "results").is_symlink():
        raise RunError("results/ is a symlink; refusing to write through it")
    (job_dir / "results").mkdir(exist_ok=True)
    return file_logger("rig-run", job_dir / "results" / "run.log")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rig-run", description=__doc__)
    ap.add_argument("job_dir", type=pathlib.Path)
    ap.add_argument("--rig", default=os.environ.get("RIG_ID"), help="rig id (env RIG_ID)")
    ap.add_argument("--registry", type=pathlib.Path,
                    default=pathlib.Path(os.environ.get("RIG_REGISTRY", DEFAULT_REGISTRY)))
    args = ap.parse_args(argv)
    if not args.rig:
        ap.error("--rig or RIG_ID required")
    log = logging.getLogger("rig-run")      # until _setup_log attaches the job log
    cancel = threading.Event()
    old = install_cancel_handlers(cancel)   # from here on SIGTERM only sets the flag
    try:
        log = _setup_log(args.job_dir)
        entry = load_registry(args.registry).get(args.rig)
        run_job(entry, args.job_dir, get_backend(entry), log, cancel)
        return 0
    except DeviceNotFound as e:             # a RuntimeError: must stay above the broad clause
        log.error("device not found: %s", e)
        return 3
    except Canceled as e:                   # also a RuntimeError
        log.error("%s", e)
        return 130
    # RuntimeError: RunError/FlashError/MeterError/SpoolError and bare hardware
    # errors; ValueError: ManifestError/RegistryError/SpecError; OSError: ENOSPC.
    except (RuntimeError, ValueError, OSError) as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        log.error("interrupted")
        return 130
    finally:
        _restore_handlers(old)


if __name__ == "__main__":
    sys.exit(main())
