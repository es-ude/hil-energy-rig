"""FakeBackend: a rig without hardware, on the real clock (spec §10).

Meter: from start() on, a 100 kS/s sample stream; a 10 000-sample Block is
handed out RIG_FAKE_LAG_S after its last sample was taken, but stamped with
the read time (sample time + a small cyclic latency that is 0 every fifth
block), so the offset estimate stays exact while cuts are pending as on
hardware. Every EMPTY_POLL_EVERY-th poll is empty.

DUT: whenever it is powered it runs the image in flash -- an old image until
program(), then the selftest pattern of rig.synth. A power cycle (boot mode)
or a reset restarts the firmware: new banner, new time origin. UART output is
a byte stream at 115200 Bd, records with leading CRLF, split into lines like
the real reader: a line is stamped when its own '\\n' arrived.
`_State.truth` gives the stream sample of every record the new image sent.

RIG_RUN_FAST shortens the firmware timeline (FAST_FRAMES frames, short detect
and flash), never the clock: rig-run compares UART stamps with its own
time.monotonic() (t_flash, t_on, deadlines) and maps them at a fixed 10 us.

Modes (env RIG_FAKE_MODE): see MODES and the spec. Other env: RIG_FAKE_LAG_S,
RIG_FAKE_FRAMES, RIG_FAKE_HANG_AT (measure|setup), RIG_FAKE_OFF_LOG.
"""
from __future__ import annotations

import dataclasses
import functools
import math
import os
import pathlib
import threading
import time
import tomllib

import numpy as np

from .backends import Block, FlashError, MeterError
from .flash import FlashTimeout
from .registry import RigEntry
from .signals import DT_S, N_SIGNALS, SAMPLE_RATE_HZ
from .synth import BOOT_DELAY_MS, FRAMES, IDLE_UA, build_selftest_span, frame_rises, span_samples
from .uart import UartLine

MODES = ("ok", "no-start", "no-end", "early-start", "end-first", "dup-start",
         "lookalike", "stale-image", "partial-line", "reboot", "bad-spec", "old-spec",
         "boot-silent", "boot-silent-after-cycle", "hw-fail", "meter-stall",
         "uart-fail", "hang", "unhealthy", "wrong-chip", "config-mismatch", "quiet")
HANG_AT = ("measure", "setup")
MS = SAMPLE_RATE_HZ // 1000      # samples per ms
BLOCK = 10_000                  # samples per Block
DEFAULT_LAG_S = 0.12            # Block delivery behind the UART (spec §10)
READ_LAT_S = (0.0, 0.003, 0.001, 0.004, 0.002)    # per Block, cyclic
EMPTY_POLL_EVERY = 7
BAUD = 115200
BYTE_S = 10 / BAUD              # 8N1
BANNER_AT = 200                 # samples after reset: rig_init's boot + spec
OUT_AFTER = 1000                # ordinary output 10 ms after banner / end line
TROUBLE_AFTER_S = 0.3           # hw-fail, meter-stall, uart-fail, hang: after the start line
STALL_GIVE_UP_S = 1.0           # collect(): no new Block this long -> MeterError
DETECT_S, FLASH_S = 0.3, 1.0
FAST_DETECT_S, FAST_FLASH_S = 0.05, 0.05   # detect >= 50 ms: stale-image lines precede t_flash
FAST_FRAMES = 3
PUMP_S = 0.02                   # pump() cadence while the fake openocd "runs"
QUIET_SIGNAL = 3
LOOKALIKES = ("x!rig,start", "!rig,start,1", "!rig,started", "!RIG,START",
              "!rig,end!", "log: !rig,end")
SIGNALS_ALL = "|".join(str(n) for n in range(N_SIGNALS))


def _mode() -> str:
    m = os.environ.get("RIG_FAKE_MODE", "ok")
    if m not in MODES:
        raise ValueError(f"RIG_FAKE_MODE={m!r}; valid: {MODES}")
    return m


def _log_off(entry: RigEntry) -> None:
    path = os.environ.get("RIG_FAKE_OFF_LOG")
    if path:
        with open(path, "a") as fh:
            fh.write(f"off {entry.rig_id}\n")


def _wire_samples(raw: str) -> int:
    """Samples the record occupies on the wire (rounded up)."""
    return -(-len(raw) * 10 * SAMPLE_RATE_HZ // BAUD)


def _rec(text: str) -> str:
    return f"\r\n{text}\r\n"           # rig_marker records (spec §4.1)


@functools.lru_cache(maxsize=4)
def _span(frames: int) -> tuple[np.ndarray, np.ndarray]:
    return build_selftest_span(frames)


class _Clock:
    """time.monotonic / time.sleep; tests pass an object with now() and sleep()."""

    @staticmethod
    def now() -> float:
        return time.monotonic()

    @staticmethod
    def sleep(s: float) -> None:
        time.sleep(max(s, 0.0))


@dataclasses.dataclass
class _Run:
    """One firmware run: from a power-on or reset to a power-off, halt or reset."""
    image: str                                  # "old" | "new"
    session: int                                # power-on count when it booted
    t_boot: float
    emissions: list[tuple[float, str, str]]     # (t_emit, raw, tag), serialized on the wire
    anchor: int | None                          # samples after boot: span sample 0 (start line)
    mask: int = 0xFF
    t_end: float = math.inf

    def emitted(self) -> list[tuple[float, str, str]]:
        return [e for e in self.emissions if e[0] < self.t_end]


class _Wire:
    """Serializes records: one starts when the previous one is out."""

    def __init__(self):
        self.items: list[tuple[int, str, str]] = []
        self.free = 0

    def send(self, items: list[tuple[int, str, str]]) -> None:
        for at, raw, tag in sorted(items, key=lambda i: i[0]):     # stable
            off = max(at, self.free)
            self.free = off + _wire_samples(raw)
            self.items.append((off, raw, tag))

    def first(self, tag: str) -> int | None:
        return next((off for off, _, t in self.items if t == tag), None)


def _env_num(name: str, kind, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return kind(raw)
    except ValueError:
        raise ValueError(f"fake: bad {name}={raw!r}: not a valid {kind.__name__}") from None


class _State:
    """One fake rig: power, flash contents, firmware runs, stream origin."""

    def __init__(self, entry: RigEntry, clock=None):
        self.entry = entry
        self.mode = _mode()
        self.clock = clock or _Clock()
        fast = bool(os.environ.get("RIG_RUN_FAST"))
        self.lag = _env_num("RIG_FAKE_LAG_S", float, DEFAULT_LAG_S)
        self.frames = _env_num("RIG_FAKE_FRAMES", int, FAST_FRAMES if fast else FRAMES)
        self.hang_at = os.environ.get("RIG_FAKE_HANG_AT", "measure")
        if not (math.isfinite(self.lag) and self.lag >= 0):
            raise ValueError(f"fake: bad RIG_FAKE_LAG_S={self.lag}: need a finite number >= 0")
        if self.frames < 1 or self.hang_at not in HANG_AT:
            raise ValueError(f"fake: bad RIG_FAKE_FRAMES={self.frames} or "
                             f"RIG_FAKE_HANG_AT={self.hang_at!r}")
        self.detect_s, self.flash_s = (FAST_DETECT_S, FAST_FLASH_S) if fast else (DETECT_S, FLASH_S)
        self.chip = entry.dut
        self.config = ""                       # program() echoes the manifest's config id
        self.image = "old"
        self.powered = False
        self.session = 0
        self.program_session: int | None = None
        self.power: list[list[float]] = []     # [t_on, t_off]
        self.runs: list[_Run] = []
        self.t_stream0: float | None = None
        self.trouble_at: float | None = None
        self.unhang = threading.Event()
        # stale-image: bytes the CDC buffered from the old image; drain() drops them
        self.stale_cdc = ("!rig,end\r\n!rig,start\r\nboot,old_fw\r\n"
                          if self.mode == "stale-image" else "")
        self.mono0, self.wall0 = self.clock.now(), time.time()

    # -- time ------------------------------------------------------------------
    def grid(self, t: float) -> float:
        """Next sample time at or after t (records and boots sit on the grid)."""
        if self.t_stream0 is None:
            return t
        return self.t_stream0 + math.ceil((t - self.t_stream0) / DT_S - 1e-6) * DT_S

    def index(self, t: float) -> int:
        return round((t - self.t_stream0) / DT_S)

    def wall(self, t_mono: float) -> float:
        return self.wall0 + (t_mono - self.mono0)

    def clk_khz(self) -> int:
        return 150000 if self.chip == "rp2350" else 125000

    # -- power and firmware ------------------------------------------------------
    def power_on(self) -> None:
        if self.powered:
            return
        t = self.grid(self.clock.now())
        self.powered = True
        self.session += 1
        self.power.append([t, math.inf])
        self.boot(t)

    def power_off(self) -> None:
        if not self.powered:
            return
        t = self.grid(self.clock.now())
        self.cut(t)
        self.powered = False
        self.power[-1][1] = t

    def cut(self, t: float) -> None:
        """Stop the running firmware at t (power off, SWD halt); drop scheduled runs."""
        self.runs = [r for r in self.runs if r.t_boot < t]
        if self.trouble_at is not None and self.trouble_at - TROUBLE_AFTER_S > t:
            self.trouble_at = None               # the run that armed it never reached its start
        for r in self.runs:
            r.t_end = min(r.t_end, t)

    def boot(self, t: float, reboot: bool = False) -> None:
        run = self._run(t, reboot)
        self.runs.append(run)
        if run.image != "new" or run.anchor is None:
            return
        t_start = t + run.anchor * DT_S
        if not reboot:                  # the watchdog reset keeps the first run's deadline
            self.trouble_at = t_start + TROUBLE_AFTER_S
        if self.mode == "reboot" and not reboot:     # watchdog reset 20 ms into frame 1
            t_reset = t_start + (int(frame_rises(self.frames)[min(1, self.frames - 1)]) + 20 * MS) * DT_S
            run.t_end = t_reset
            self.boot(t_reset, reboot=True)

    def _run(self, t: float, reboot: bool) -> _Run:
        clk, w = self.clk_khz(), _Wire()
        if self.image == "old":
            if self.mode == "stale-image":
                w.send([(MS, _rec(f"boot,old_fw,chip={self.chip},sys_clk_khz={clk},dwt_cyccnt=yes"), "boot"),
                        (MS, _rec("spec,config=old_cfg,signals=0"), "spec"),
                        (MS, _rec("!rig,start"), "start"),
                        (MS, _rec("!rig,end"), "end")])
            return self._mk("old", t, w, None)
        mode = "ok" if reboot else self.mode
        if mode == "boot-silent" or (mode == "boot-silent-after-cycle"
                                     and self.session != self.program_session):
            return self._mk("new", t, w, None)
        b = BANNER_AT
        spec = {"bad-spec": "err,signals,range",
                "old-spec": f"spec,config={self.config},chan=D0:a|D1:b"}.get(
            mode, f"spec,config={self.config},signals={SIGNALS_ALL}")
        start_at = {"early-start": b, "end-first": b + (BOOT_DELAY_MS + 50) * MS}.get(
            mode, b + BOOT_DELAY_MS * MS)
        pre = [(b, _rec(f"boot,rig_fake,chip={self.chip},sys_clk_khz={clk},dwt_cyccnt=yes"), "boot"),
               (b, _rec(spec), "err" if mode == "bad-spec" else "spec")]
        if mode == "partial-line":
            pre += [(0, "\x00", "out"),                      # garbage byte at power-on
                    (start_at - MS, "progress 1/3", "out")]   # printf without newline
        if mode == "end-first":
            pre.append((b + BOOT_DELAY_MS * MS, _rec("!rig,end"), "end"))
        if mode == "lookalike":
            pre += [(b + 50 * MS, s + "\r\n", "out") for s in LOOKALIKES]
        if mode != "no-start":
            pre.append((start_at, _rec("!rig,start"), "start"))
        pre.append((b + OUT_AFTER, "fake app ready\r\n", "out"))
        w.send(pre)
        a = w.first("start")
        if a is None:
            return self._mk("new", t, w, None)
        n = span_samples(self.frames)
        post = []
        if mode == "dup-start":
            post.append((a + 20 * MS, _rec("!rig,start"), "start"))
        if mode == "lookalike":
            post += [(a + 25 * MS, s + "\r\n", "out") for s in LOOKALIKES]
        if mode != "no-end":
            post.append((a + n, _rec("!rig,end"), "end"))
        post.append((a + n + OUT_AFTER, "fake app done\r\n", "out"))
        w.send(post)
        mask = 0xFF & ~(1 << QUIET_SIGNAL) if mode == "quiet" else 0xFF
        return self._mk("new", t, w, a, mask)

    def _mk(self, image: str, t: float, w: _Wire, anchor: int | None, mask: int = 0xFF) -> _Run:
        em = [(t + off * DT_S, raw, tag) for off, raw, tag in w.items]
        return _Run(image, self.session, t, em, anchor, mask)

    def program(self, config: str) -> None:
        self.config = ("stale_" if self.mode == "config-mismatch" else "") + config
        self.image = "new"
        self.program_session = self.session
        self.boot(self.grid(self.clock.now()))     # openocd's final 'reset'

    def hang(self) -> None:
        """Wedged like a stuck USB read: no pump, no cancel; only SIGKILL ends it.
        Tests set `unhang` to let the thread go."""
        self.unhang.wait()
        raise MeterError("fake: released from hang")

    # -- samples -----------------------------------------------------------------
    def samples(self, a: int, b: int) -> tuple[np.ndarray, np.ndarray]:
        """Stream samples [a, b): 0 while unpowered, idle while powered, the
        selftest span of each run from its start line on."""
        cur = np.zeros(b - a, dtype=np.float32)
        bits = np.zeros(b - a, dtype=np.uint8)

        def rng(t0: float, t1: float) -> tuple[int, int]:
            lo = max(a, self.index(t0))
            hi = b if t1 == math.inf else min(b, self.index(t1))
            return lo, hi

        for t_on, t_off in self.power:
            lo, hi = rng(t_on, t_off)
            cur[max(lo - a, 0):max(hi - a, 0)] = IDLE_UA
        for run in self.runs:
            if run.anchor is None:
                continue
            s_cur, s_bits = _span(self.frames)
            s0 = self.index(run.t_boot) + run.anchor
            lo, hi = rng(run.t_boot, run.t_end)
            lo, hi = max(lo, s0), min(hi, s0 + len(s_cur))
            if lo >= hi:
                continue
            cur[lo - a:hi - a] = s_cur[lo - s0:hi - s0]
            bits[lo - a:hi - a] = s_bits[lo - s0:hi - s0] & run.mask
        return cur, bits

    # -- ground truth for tests ---------------------------------------------------
    @property
    def truth(self) -> dict:
        """Stream sample indices (None before meter.start()) of the latest
        power-on and of every record the new image sent in this power session.
        start_sample is the first start, end_sample the first end after it.
        Records scheduled but not yet sent are included until a cut drops them."""
        if self.t_stream0 is None or not self.power:
            return {"power_on_sample": None, "boot_samples": [], "start_sample": None,
                    "end_sample": None, "events": []}
        events = [(self.index(t), tag) for r in self.runs
                  if r.image == "new" and r.session == self.session
                  for t, _, tag in r.emitted() if tag != "out"]
        start = next((s for s, tag in events if tag == "start"), None)
        end = next((s for s, tag in events if tag == "end" and start is not None and s > start), None)
        return {"power_on_sample": self.index(self.power[-1][0]),
                "boot_samples": [s for s, tag in events if tag == "boot"],
                "start_sample": start, "end_sample": end, "events": events}

    def trouble(self) -> bool:
        return self.trouble_at is not None and self.clock.now() >= self.trouble_at


class FakeMeter:
    def __init__(self, st: _State):
        self.st = st
        self._running = False
        self._n = 0                 # samples handed out
        self._k = 0                 # Blocks handed out
        self._polls = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._running = False
        self.st.power_off()
        _log_off(self.st.entry)

    def power_on(self):
        self.st.power_on()

    def power_off(self):
        self.st.power_off()

    def start(self):
        self.st.t_stream0 = self.st.clock.now()
        self._running, self._n, self._k, self._polls = True, 0, 0, 0

    def stop(self):
        self._running = False       # undelivered samples are gone, as on the PPK2

    def poll(self) -> list[Block]:
        st = self.st
        if not self._running:
            return []
        if st.trouble():
            if st.mode == "hw-fail":
                raise MeterError("fake: PPK2 fetch thread died (RIG_FAKE_MODE=hw-fail)")
            if st.mode == "hang" and st.hang_at == "measure":
                st.hang()
            if st.mode == "meter-stall":
                return []
        self._polls += 1
        if self._polls % EMPTY_POLL_EVERY == 0:
            return []
        now, out = st.clock.now(), []
        while True:
            n = self._n + BLOCK
            t_read = st.t_stream0 + n * DT_S + READ_LAT_S[self._k % len(READ_LAT_S)]
            if t_read + st.lag > now:
                break
            cur, bits = st.samples(self._n, n)
            out.append(Block(cur, bits, t_read, n))
            self._n, self._k = n, self._k + 1
        return out

    def collect(self, seconds: float) -> tuple[np.ndarray, np.ndarray]:
        """Hand tools: `seconds` of samples, built on poll() like Ppk2Rig."""
        want = int(round(seconds * SAMPLE_RATE_HZ))
        own = not self._running
        if own:
            self.start()
        cur, bits, got = [], [], 0
        last = self.st.clock.now()
        try:
            while got < want:
                blocks = self.poll()
                for blk in blocks:
                    cur.append(blk.current_uA)
                    bits.append(blk.bits)
                    got += len(blk.bits)
                if blocks:
                    last = self.st.clock.now()
                elif self.st.clock.now() - last > self.st.lag + STALL_GIVE_UP_S:
                    raise MeterError("fake: no samples (RIG_FAKE_MODE=meter-stall?)")
                else:
                    self.st.clock.sleep(PUMP_S)
        finally:
            if own:
                self.stop()
        return np.concatenate(cur)[:want], np.concatenate(bits)[:want]


class FakeFlasher:
    def __init__(self, st: _State):
        self.st = st

    def _busy(self, step: str, dur: float, budget_s: float, pump) -> None:
        """openocd running: pump() every PUMP_S; killed when the budget is spent.
        Raises rig.flash.FlashTimeout like the real flasher (one attempt), so
        rig-run can tell 'timeout_s ran out during <step>' from a flash error."""
        clock = self.st.clock
        end = clock.now() + min(dur, budget_s)
        while True:
            pump()
            left = end - clock.now()
            if left <= 0:
                break
            clock.sleep(min(PUMP_S, left))
        if dur > budget_s:
            raise FlashTimeout(step, 1, 1, budget_s)

    def detect(self, budget_s: float, pump) -> str:
        self._busy("detect", self.st.detect_s, budget_s, pump)
        if not self.st.powered:
            raise FlashError("fake: no known chip behind the probe: is the DUT powered?")
        if self.st.mode == "wrong-chip":
            return "rp2040" if self.st.chip == "rp2350" else "rp2350"
        return self.st.chip

    def program(self, elf: pathlib.Path, budget_s: float, pump) -> None:
        elf = pathlib.Path(elf)
        if not elf.is_file():
            raise FlashError(f"fake: elf not found: {elf}")
        if not self.st.powered:
            raise FlashError("fake: no known chip behind the probe: is the DUT powered?")
        if self.st.mode == "hang" and self.st.hang_at == "setup":
            self.st.hang()
        self.st.cut(self.st.grid(self.st.clock.now()))     # openocd halts the old core first
        self._busy("flash", self.st.flash_s, budget_s, pump)
        try:                                   # echo the submitter's config id like a
            m = tomllib.loads((elf.parent / "manifest.toml").read_text())   # real build
            cid = m["firmware"]["config_id"]
        except (OSError, ValueError, KeyError):
            cid = "unknown"
        self.st.program(cid)


class FakeUart:
    def __init__(self, st: _State):
        self.st = st
        self._running = False
        self._t_start = 0.0
        self._buf = ""                  # bytes of the line not yet terminated
        self._run, self._em, self._ch = 0, 0, 0    # cursor in st.runs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._running = False

    def drain(self):
        """Like reset_input_buffer(): everything received so far is dropped."""
        self.st.stale_cdc = ""
        self._advance(self.st.clock.now())
        self._buf = ""

    def start(self):
        if self._running:
            raise RuntimeError("fake: UART reader already running")
        self._running = True
        self._t_start = self.st.clock.now()

    def poll(self) -> list[UartLine]:
        if not self._running:
            return []
        if self.st.mode == "uart-fail" and self.st.trouble():
            # same type and prefix as SerialUart.poll when its reader thread dies
            raise RuntimeError("UART reader failed: fake (RIG_FAKE_MODE=uart-fail)")
        return self._advance(self.st.clock.now())

    def stop(self) -> list[UartLine]:
        if not self._running:
            return []
        lines = self._advance(self.st.clock.now())
        self._running = False
        return lines

    def _line(self, out: list[UartLine], t: float) -> None:
        text, self._buf = self._buf.rstrip("\r"), ""
        if text:
            t = max(t, self._t_start)              # bytes buffered before start(): read then
            out.append(UartLine(text, t, self.st.wall(t)))

    def _advance(self, now: float) -> list[UartLine]:
        out: list[UartLine] = []
        st = self.st
        if st.stale_cdc:
            for c in st.stale_cdc:
                if c == "\n":
                    self._line(out, self._t_start)
                else:
                    self._buf += c
            st.stale_cdc = ""
        while self._run < len(st.runs):
            run = st.runs[self._run]
            if run.t_boot > now:
                break
            while self._em < len(run.emissions):
                t_emit, raw, _ = run.emissions[self._em]
                if t_emit >= run.t_end:            # cut: the rest was never sent
                    self._em = len(run.emissions)
                    break
                if t_emit > now:
                    return out
                while self._ch < len(raw):
                    t = t_emit + (self._ch + 1) * BYTE_S
                    if t > now:
                        return out
                    c = raw[self._ch]
                    self._ch += 1
                    if c == "\n":
                        self._line(out, t)
                    else:
                        self._buf += c
                self._em, self._ch = self._em + 1, 0
            if run.t_end > now:                    # may still be cut or send more
                return out
            self._run, self._em, self._ch = self._run + 1, 0, 0
        return out


class FakeBackend:
    name = "fake"

    def __init__(self, clock=None):
        self._clock = clock
        self._states: dict[str, _State] = {}

    def _st(self, entry: RigEntry) -> _State:
        if entry.rig_id not in self._states:
            self._states[entry.rig_id] = _State(entry, self._clock)
        return self._states[entry.rig_id]

    def health(self, entry: RigEntry) -> str | None:
        return "fake: unhealthy (RIG_FAKE_MODE)" if _mode() == "unhealthy" else None

    def force_off(self, entry: RigEntry) -> None:
        if entry.rig_id in self._states:
            self._states[entry.rig_id].power_off()
        _log_off(entry)

    def meter(self, entry: RigEntry) -> FakeMeter:
        return FakeMeter(self._st(entry))

    def flasher(self, entry: RigEntry) -> FakeFlasher:
        return FakeFlasher(self._st(entry))

    def uart(self, entry: RigEntry) -> FakeUart:
        return FakeUart(self._st(entry))
