"""rig-run's state machine (spec §4.3, §5, §6).

rig-run's pump feeds it in arrival order -- meter blocks (add_blocks), UART
lines (handle_line), then resolve(now). No device I/O, no sleeping and no
clock of its own: stamps come with the data and `now` from the caller, so
the tests drive it with synthetic lines and reads.

Cuts are pending targets (§6). An event's sample index is computed once the
meter delivered a read stamped after the event; it is normally ahead of the
samples received when the line arrives. The start cut takes its samples from
the pre-start ring or discards incoming ones up to its index; the end cut
keeps appending up to its index and then truncates.

Warnings are aggregated (§5.3): counted per kind, the first
MAX_WARNINGS_IN_META distinct messages kept for meta, logging rate-limited --
a firmware that floods a warning condition cannot grow meta, memory or
run.log without bound.
"""
from __future__ import annotations

import collections
import logging
import math
import time
from collections.abc import Callable, Iterable

import numpy as np

from .backends import Block
from .manifest import Manifest
from .registry import RigEntry
from .results import UartCsv, iso_ms
from .signals import DT_S, SAMPLE_RATE_HZ
from .sync import OffsetEstimator, tx_time_s
from .trace import TraceWriter
from .uart import (CONTROL_END, CONTROL_START, ERR_RECORD, FirmwareSpec, SpecError, UartLine,
                   clean, control_event, is_boot_record, parse_banner)

EXPECTED_SYS_CLK_KHZ = {"rp2350": 150000, "rp2040": 125000}
MAX_EVENTS_IN_META = 100        # [[events]] in meta.toml; uart.csv keeps all of them
MAX_WARNINGS_IN_META = 20       # distinct warning messages in meta.toml (+ warnings_total)
WARN_LOG_FIRST = 10             # each warning kind: log the first N occurrences,
WARN_LOG_EVERY = 1000           # then every Nth with its count
BOOT_BANNER_S = 5.0             # boot mode: the measured boot's banner must validate within this

# WAIT: before the measurement; MEASURING: span running; DRAIN: end decided,
# waiting for the end sample; DONE: trace cut, later lines are 'post'.
WAIT, MEASURING, DRAIN, DONE = "wait", "measuring", "drain", "done"


class RunError(RuntimeError):
    pass


class Canceled(RuntimeError):
    """SIGTERM/SIGINT or a cancel request; rig-run's pump raises it at a safe point."""


def check_spec(spec: FirmwareSpec, manifest: Manifest, entry: RigEntry) -> None:
    """Manifest = submitter's claim; spec line = flashed firmware's truth."""
    if spec.chip != entry.dut:
        raise RunError(f"firmware reports chip {spec.chip}, rig {entry.rig_id} is {entry.dut}")
    if spec.config != manifest.config_id:
        raise RunError(f"firmware config {spec.config} but manifest config_id "
                       f"{manifest.config_id}: wrong or stale .elf?")
    exp = EXPECTED_SYS_CLK_KHZ.get(entry.dut)
    if exp and abs(spec.sys_clk_khz - exp) > exp * 0.01:
        raise RunError(f"sys_clk {spec.sys_clk_khz} kHz, expected {exp} kHz for {entry.dut}")
    for n in sorted(spec.signals):
        if entry.logic_map and f"d{n}" not in entry.logic_map:
            raise RunError(f"firmware drives signal {n} but rig {entry.rig_id} has no "
                           f"D{n} wired (logic_map)")


def no_start_message(manifest: Manifest) -> str:
    """One message for both ways WAIT_START fails: the deadline passed, or a
    start stamped after it arrived (§4.3)."""
    return (f"no measurement start within timeout_s={manifest.timeout_s} "
            f"(no valid {CONTROL_START} from the firmware; see uart.csv)")


def max_samples(seconds: float) -> int:
    """floor(seconds * SAMPLE_RATE_HZ) as the submitter wrote the decimal: round() yields that
    count m or m+1; fl(m/R) <= x so m is never decremented (a representable duration loses no
    sample), and fl((m+1)/R) > x strictly, so m+1 is always decremented."""
    n = round(seconds * SAMPLE_RATE_HZ)
    if n / SAMPLE_RATE_HZ > seconds:
        n -= 1
    return n


class Session:
    def __init__(self, manifest: Manifest, entry: RigEntry, uart_csv: UartCsv,
                 log: logging.Logger, new_writer: Callable[[], TraceWriter], *,
                 pre_start_s: float, sync_window_s: float, deadline: float = math.inf,
                 boot_banner_s: float = BOOT_BANNER_S, wall_minus_mono: float | None = None):
        self.manifest, self.entry, self.uart_csv, self.log = manifest, entry, uart_csv, log
        self._new_writer = new_writer
        self.deadline = deadline        # monotonic t0 + timeout_s: last stamp a start / t_on may carry
        self.mode = manifest.start
        self.boot_banner_s = boot_banner_s
        self.n_max = max_samples(manifest.max_duration_s)
        self.est = OffsetEstimator(DT_S, sync_window_s)
        self._pre_start_n = round(pre_start_s * SAMPLE_RATE_HZ)
        self._wall = (time.time() - time.monotonic()) if wall_minus_mono is None else wall_minus_mono
        self.state = WAIT
        self.closed = False             # after an error / at cleanup: lines are only logged
        self.t_flash: float | None = None
        self.t_on: float | None = None
        # banner of the current fresh boot (§4.3)
        self._boot: str | None = None
        self._reboot = False            # current boot line came while measuring
        self._await_spec = False        # current fresh boot's spec/err not seen yet
        self.banner_ok = False          # current fresh boot has a valid spec
        self.spec: FirmwareSpec | None = None      # banner of the measured image
        self.measured_banner_ok = False            # boot mode: banner after t_on validated
        self.events: list[dict] = []
        self.events_total = 0
        self.reboots = 0
        self.warning_counts: collections.Counter[str] = collections.Counter()   # per kind
        self.warnings: list[str] = []   # first MAX_WARNINGS_IN_META distinct messages
        self.warnings_total = 0
        # stream
        self.n_seen = 0
        self._t_read: float | None = None          # stamp of the latest meter read
        # (first sample, current, bits, read stamp) of the reads before the start cut
        self._ring: collections.deque[tuple[int, np.ndarray, np.ndarray, float]] = collections.deque()
        self._ring_n = 0
        self.writer: TraceWriter | None = None
        # cuts
        self.t_start: float | None = None          # stamp of the start event, or t_on
        self._start_ev: tuple[float, float] | None = None   # (stamp, tx) while pending
        self.start_sample: int | None = None
        self._o_start: float | None = None
        self._spread: float | None = None
        self.start_cut_clamped_ms: float | None = None
        self._end_ev: tuple[float, float] | None = None
        self._end_target: int | None = None        # trace length to cut to
        self._t_n_max: float | None = None         # stamp of the read that delivered sample n_max
        self.end_reason: str | None = None
        self._drain_t0: float | None = None
        self.end_cut_clamped_ms: float | None = None
        self.ended_by_wall_clock = False
        self.stream_gap_ms: float | None = None

    # -- UART -------------------------------------------------------------

    def handle_line(self, line: UartLine) -> None:
        """One line, strictly in arrival order. Raises RunError for the
        §4.3 failures, after the line is in uart.csv."""
        text = clean(line.text)
        if not text:
            return                      # the leading \r\n of every record
        ev = control_event(text)
        t = line.t_mono
        if self.t_flash is None or t < self.t_flash:
            # old image or stale CDC bytes: logged only, never parsed
            return self._row(line, "preflash", "ignored:before flash" if ev else "")
        if self.closed or self.state in (DRAIN, DONE):
            kind = None
            if (not self.closed and self.mode == "boot" and not self.measured_banner_ok
                    and self.t_on is not None and t >= self.t_on and ev is None):
                # §5.2: the span ended before the measured banner validated;
                # rig-run keeps reading until t_on + BOOT_BANNER_S for it
                kind = self._record(text)
            if kind in ("spec", "err") and self._banner_late(t):
                return self._late_banner(line, "post")
            self._row(line, "post")
            if kind == "boot":
                self._on_boot(text, reboot=False)
            elif kind is not None:
                self._on_spec(text, kind)
            return
        if self.t_on is not None and t < self.t_on:
            # the unmeasured post-flash run, read after the power cycle
            return self._row(line, "pre", "ignored:before measurement" if ev else "")
        phase = "measure" if self.state == MEASURING else "pre"
        if ev is not None:
            return self._control(line, ev, phase)
        kind = self._record(text)
        if kind == "boot":
            reboot = phase == "measure" and self._boot is not None
            self._row(line, phase, "reboot" if reboot else "")
            self._on_boot(text, reboot)
        elif kind is not None and self._banner_late(t):
            self._late_banner(line, phase)
        elif kind is not None:
            self._row(line, phase)
            self._on_spec(text, kind)
        else:
            self._row(line, phase)

    def _banner_late(self, t: float) -> bool:
        """Boot mode: the measured boot's spec/err stamped after t_on +
        BOOT_BANNER_S. The stamp decides, not when the line was read (§5.2)."""
        return (self.t_on is not None and not self.measured_banner_ok and not self._reboot
                and t > self.t_on + self.boot_banner_s)

    def _late_banner(self, line: UartLine, phase: str) -> None:
        """Logged, never validated: measured_banner_ok stays False and rig-run
        fails the job with the boot-banner error (its bound has passed)."""
        self._row(line, phase, "ignored:after BOOT_BANNER_S")
        self._await_spec = False

    def _record(self, text: str) -> str | None:
        """'boot' / 'spec' / 'err' for a library record, None for application
        output (INTERFACE.md §3: only '!rig,' lines are reserved). A boot line
        counts with the boot record's shape; spec and err only as the first
        such line after a fresh boot -- later ones are the application's."""
        if is_boot_record(text):
            return "boot"
        if self._await_spec:
            if text.partition(",")[0] == "spec":
                return "spec"
            if text.startswith(ERR_RECORD):
                return "err"
        return None

    def _control(self, line: UartLine, ev: str, phase: str) -> None:
        if self.mode == "boot":
            if phase == "pre":
                return self._row(line, phase, "ignored:before measurement")
            if ev == "start":
                return self._row(line, phase, "ignored:boot mode")
            self._row(line, phase, "end")
            return self._request_end(line)
        if self._boot is None:
            return self._row(line, phase, "ignored:no fresh boot")
        if self.state == MEASURING:
            if ev == "start":
                self._warn("duplicate start", "duplicate start ignored (measurement already running)")
                return self._row(line, phase, "ignored:duplicate start")
            self._row(line, phase, "end")
            return self._request_end(line)
        if ev == "end":
            self._row(line, phase, "error:end before start")
            raise RunError("firmware sent end before start")
        if line.t_mono > self.deadline:
            # the stamp decides, not when the line was read (§4.3)
            self._row(line, phase, "ignored:after timeout")
            raise RunError(no_start_message(self.manifest))
        if not self.banner_ok:
            self._row(line, phase, "error:start before spec")
            raise RunError("start before a valid spec line")
        self._row(line, phase, "start")
        self._begin(line.t_mono, tx_time_s(CONTROL_START))

    def _on_boot(self, text: str, reboot: bool) -> None:
        if reboot:
            self.reboots += 1
            self._warn("reboot", "DUT reset during the measurement (boot line); measurement continues")
        self._boot, self._reboot, self.banner_ok = text, reboot, False
        self._await_spec = True

    def _on_spec(self, text: str, key: str) -> None:
        self._await_spec = False        # one banner per boot; later spec/err lines are output
        try:
            if key == "err":
                raise RunError(f"firmware rejected its signal config: {text}")
            spec = parse_banner([self._boot, text])
            check_spec(spec, self.manifest, self.entry)
        except (SpecError, RunError) as e:
            if self._reboot:
                self._warn("reboot banner", f"banner after the reset is invalid: {e}")
                return
            raise RunError(f"invalid banner: {e}") from e
        if self._reboot:
            if self.spec is not None and spec != self.spec:
                self._warn("reboot banner",
                           f"banner after the reset differs: {spec.name} config={spec.config} "
                           f"signals={sorted(spec.signals)}")
            return
        self.banner_ok = True
        self.spec = spec
        if self.t_on is not None:       # boot mode: only lines stamped >= t_on get here
            self.measured_banner_ok = True

    def _row(self, line: UartLine, phase: str, event: str = "") -> None:
        self.uart_csv.write(phase, line, event)
        if event:
            self.events_total += 1
            if len(self.events) < MAX_EVENTS_IN_META:
                self.events.append({"t": iso_ms(line.t_wall), "phase": phase,
                                    "line": clean(line.text), "action": event})

    def _warn(self, kind: str, msg: str) -> None:
        """Counted per kind; the first MAX_WARNINGS_IN_META distinct messages
        go to meta; each kind is logged WARN_LOG_FIRST times, then every
        WARN_LOG_EVERY-th time with its count (§5.3: bounded under a flood)."""
        self.warning_counts[kind] += 1
        self.warnings_total += 1
        c = self.warning_counts[kind]
        if c <= WARN_LOG_FIRST:
            self.log.warning("%s", msg)
        elif c % WARN_LOG_EVERY == 0:
            self.log.warning("%s (%d times so far)", msg, c)
        if len(self.warnings) < MAX_WARNINGS_IN_META and msg not in self.warnings:
            self.warnings.append(msg)

    # -- measurement boundaries -------------------------------------------

    def prepare_writer(self) -> None:
        """Create the trace files (idempotent). Boot mode: rig-run calls it
        before taking t_on, so no file I/O sits between t_on and power_on()."""
        if self.writer is None:
            self.writer = self._new_writer()

    def _begin(self, t: float, tx: float) -> None:
        self.state = MEASURING
        self.t_start = t
        self._start_ev = (t, tx)
        self.prepare_writer()           # uart mode: the cut maps from the line's stamp

    def begin_at(self, t_on: float) -> None:
        """Boot mode: the measurement starts at the sample mapped from t_on,
        taken right before the measured power_on() (§5.2); call
        prepare_writer() before taking it. timeout_s covers everything up to
        t_on, so a t_on after the deadline is refused."""
        if t_on > self.deadline:
            raise RunError(f"timeout_s={self.manifest.timeout_s} exhausted during boot power "
                           f"cycle (t_on {(t_on - self.deadline) * 1e3:.0f} ms after the deadline)")
        self.t_on = t_on
        self._boot, self._reboot, self.banner_ok = None, False, False
        self._await_spec = False
        self._begin(t_on, 0.0)

    def _request_end(self, line: UartLine) -> None:
        self.state = DRAIN
        self._end_ev = (line.t_mono, tx_time_s(CONTROL_END))

    # -- meter ------------------------------------------------------------

    def add_blocks(self, blocks: Iterable[Block]) -> None:
        for b in blocks:
            k = len(b.current_uA)
            self.est.add(b.t_read, b.n_total)
            self.n_seen = b.n_total
            self._t_read = b.t_read
            if not k or self.state == DONE:
                continue
            first = b.n_total - k
            if self.start_sample is not None:
                self._append(first, b.current_uA, b.bits, b.t_read)
                continue
            self._ring.append((first, b.current_uA, b.bits, b.t_read))     # pre-start ring
            self._ring_n += k
            while self._ring and self._ring_n - len(self._ring[0][1]) >= self._pre_start_n:
                self._ring_n -= len(self._ring.popleft()[1])

    def _append(self, first: int, cur: np.ndarray, bits: np.ndarray, t_read: float) -> None:
        lo = self.start_sample - first
        if lo >= len(cur):
            return                      # still before the start sample: discarded
        lo = max(lo, 0)
        self.writer.append(cur[lo:], bits[lo:])
        if self._t_n_max is None and self.writer.n >= self.n_max:
            self._t_n_max = t_read      # when the max_duration end cut was read

    def resolve(self, now: float, cut_wait_s: float) -> None:
        """Turn pending cuts into sample indices and end the span once its
        last sample is in the trace (or the bounded wait expired)."""
        if self._start_ev is not None:
            self._resolve_start(now, cut_wait_s)
        if self.start_sample is None or self.state not in (MEASURING, DRAIN):
            return
        n = self.writer.n
        if self.state == MEASURING:
            if n < self.n_max:
                return
            self.state = DRAIN          # max_duration_s reached; later lines are 'post'
        if self._drain_t0 is None:
            self._drain_t0 = now
        if self._end_target is None:
            if self._end_ev is None:
                self._set_target(self.n_max, "max_duration")
            elif self.est.ready(self._end_ev[0]):
                t, tx = self._end_ev
                self._set_target(self.est.sample_at(t, tx) - self.start_sample, "end")
        if self._end_target is not None and n >= self._end_target:
            self._finish(self._end_target)
        elif now - self._drain_t0 > cut_wait_s:
            if self._end_target is None:    # no read after the end: map with the start offset
                t, tx = self._end_ev
                self._set_target(round((t - tx - self._o_start) / DT_S) - self.start_sample, "end")
            if self._end_target <= n:
                self._finish(self._end_target)
                return
            self.end_cut_clamped_ms = (self._end_target - n) * DT_S * 1e3
            self._warn("end cut clamped",
                       f"end cut clamped by {self.end_cut_clamped_ms:.1f} ms: the meter did "
                       f"not deliver the end sample within {cut_wait_s:g} s")
            self._finish(n)

    def _resolve_start(self, now: float, cut_wait_s: float) -> None:
        t, tx = self._start_ev
        if not self.est.ready(t):
            if now - t > cut_wait_s:
                raise RunError(f"no meter data within {cut_wait_s:g} s after the measurement start")
            return
        s = self.est.sample_at(t, tx)
        self._o_start = self.est.offset(t)
        self._spread = self.est.spread(t)
        floor = self._ring[0][0] if self._ring else self.n_seen
        if s < floor:
            self.start_cut_clamped_ms = (floor - s) * DT_S * 1e3
            self._warn("start cut clamped",
                       f"start cut clamped by {self.start_cut_clamped_ms:.1f} ms "
                       "(older than the pre-start ring)")
            s = floor
        self._start_ev = None
        self.start_sample = s
        ring, self._ring, self._ring_n = self._ring, collections.deque(), 0
        for first, cur, bits, t_read in ring:
            self._append(first, cur, bits, t_read)
        self.log.info("measurement start at sample %d", s)

    def _set_target(self, rel: int, reason: str) -> None:
        rel = max(rel, 0)
        if rel > self.n_max:            # both limits: the smaller index wins and names the reason
            rel, reason = self.n_max, "max_duration"
        self._end_target, self.end_reason = rel, reason

    def _finish(self, n: int, t_end: float | None = None) -> None:
        """Cut the trace to n samples. t_end: monotonic time of the end cut;
        default from the end reason -- the end line's stamp, else the read
        that delivered sample n_max (or the latest read, if it never came)."""
        self.writer.truncate(n)
        self.state = DONE
        self._ring.clear()
        if t_end is None:
            if self.end_reason == "end":
                t_end = self._end_ev[0]
            else:
                t_end = self._t_n_max if self._t_n_max is not None else self._t_read
        # Lost samples raise the offset estimate (§6). Evaluated at the real
        # time of the cut: a time rebuilt from the received sample count lies
        # early by the lost duration, where the envelope still sees the reads
        # from before the loss.
        try:
            self.stream_gap_ms = (self.est.offset(t_end) - self._o_start) * 1e3
        except ValueError:              # no read within the window around t_end
            self.stream_gap_ms = None
        self.log.info("measurement end: %s after %d samples (%.3f s)",
                      self.end_reason, n, n / SAMPLE_RATE_HZ)

    def end_by_wall_clock(self) -> None:
        """Backstop (§5.1): max_duration_s + MAX_OVERRUN_S passed on the wall
        clock with a short trace -- the stream lost samples."""
        if self.start_sample is None:
            raise RunError("measurement start was never mapped to a sample (no meter data)")
        self.ended_by_wall_clock = True
        self.end_reason = "max_duration"
        n = min(self.writer.n, self.n_max)
        self._warn("wall clock end",
                   f"max_duration_s ended by the wall clock with {n} of {self.n_max} samples")
        self._finish(n, self._t_read)   # now, as far as the meter's reads tell

    # -- results ----------------------------------------------------------

    def meta(self) -> dict:
        """The span's part of meta.toml (§8.2); rig-run adds the rest."""
        m: dict = {"start_mode": self.mode, "events_total": self.events_total,
                   "events": list(self.events)}
        if self.start_sample is not None:
            t0 = self._o_start + self.start_sample * DT_S + self._wall
            n = self.writer.n
            m.update(start_sample=self.start_sample, duration_s=n / SAMPLE_RATE_HZ,
                     measurement_start=iso_ms(t0), measurement_end=iso_ms(t0 + n * DT_S),
                     offset_spread_ms=self._spread * 1e3)
        if self.state == DONE:
            m["end_reason"] = self.end_reason
        for key in ("start_cut_clamped_ms", "end_cut_clamped_ms", "stream_gap_ms"):
            if getattr(self, key) is not None:
                m[key] = getattr(self, key)
        if self.ended_by_wall_clock:
            m["ended_by_wall_clock"] = True
        if self.reboots:
            m["reboots"] = self.reboots
        if self.warnings_total:
            m["warnings"] = list(self.warnings)             # capped, distinct
            m["warnings_total"] = self.warnings_total
        return m
