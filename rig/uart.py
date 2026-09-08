"""UART records from the DUT (INTERFACE-419.md §3) and the serial reader."""
from __future__ import annotations

import dataclasses
import math
import threading
import time

import serial

DEFAULT_BAUD = 115200
WINDOW_MARKER = "window"


class SpecError(ValueError):
    pass


def clean(line: str) -> str:
    """Drop control characters: the first byte after power-on often flips."""
    return "".join(c for c in line if c.isprintable()).strip()


def parse_tolerant(lines: list[str]) -> tuple[list[dict], list[str]]:
    """'key,v1,v2,...' -> dicts; anything else goes to `rest` (never raises)."""
    parsed, rest = [], []
    for line in lines:
        line = clean(line)
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2 or not parts[0]:
            rest.append(line)
            continue
        parsed.append({"key": parts[0], "fields": parts[1:], "raw": line})
    return parsed, rest


def _kv(fields: list[str]) -> dict[str, str]:
    return {k: v for k, _, v in (f.partition("=") for f in fields) if v != ""}


PHASE_CYC_KEYS = {"forward": "fwd_cyc", "backward": "bwd_cyc", "optim": "opt_cyc"}


@dataclasses.dataclass(frozen=True)
class FirmwareSpec:
    name: str
    chip: str
    sys_clk_khz: int
    dwt_cyccnt: bool
    steps_per_window: int
    markers: dict[str, int]
    phase_us: dict[str, int]
    idle_ms: int
    config: str | None = None      # firmware's config id (spec line), None if unreported
    batch: int = 1                 # forward/backward passes per optimizer step

    def window_ms(self) -> float:
        return self.steps_per_window * sum(self.phase_us.values()) / 1000.0 + self.idle_ms


def parse_banner(lines: list[str]) -> FirmwareSpec:
    """Firmware self-description: the LAST 'boot' line and the 'spec' after it."""
    parsed, _ = parse_tolerant(lines)
    boot_idx = [i for i, p in enumerate(parsed) if p["key"] == "boot"]
    if not boot_idx:
        raise SpecError("no 'boot' line from the firmware")
    i = boot_idx[-1]
    boot = parsed[i]
    spec = next((p for p in parsed[i + 1:] if p["key"] == "spec"), None)
    if spec is None:
        raise SpecError("no 'spec' line after the last 'boot' line")
    b = _kv(boot["fields"][1:])
    s = _kv(spec["fields"])
    try:
        markers = {}
        for item in s["markers"].split("|"):
            ch, _, name = item.partition(":")
            markers[name] = int(ch.lstrip("D"))
        phase_us = {k[:-3]: int(v) for k, v in s.items() if k.endswith("_us")}
        fs = FirmwareSpec(
            name=boot["fields"][0],
            chip=b["chip"],
            sys_clk_khz=int(b["sys_clk_khz"]),
            dwt_cyccnt=b.get("dwt_cyccnt") == "yes",
            steps_per_window=int(s["steps_per_window"]),
            markers=markers,
            phase_us=phase_us,
            idle_ms=int(s.get("idle_ms", 0)),
            config=s.get("config"),
            batch=int(s.get("batch", 1)),
        )
    except (KeyError, ValueError) as e:
        raise SpecError(f"malformed banner: {e}: {boot['raw']} / {spec['raw']}") from None
    if WINDOW_MARKER not in fs.markers:
        raise SpecError(f"markers lack a '{WINDOW_MARKER}' channel: {s['markers']}")
    return fs


def expected_occurrences(name: str, steps: int, batch: int) -> int:
    """How often a marker goes high per window: forward/backward once per
    sample (steps*batch), optim once per step, the window itself once."""
    if name == WINDOW_MARKER:
        return 1
    if name in ("forward", "backward"):
        return steps * batch
    return steps


@dataclasses.dataclass(frozen=True)
class WinLine:
    nr: int
    steps: int
    us: int
    cyc: int
    extra: dict[str, str] = dataclasses.field(default_factory=dict)

    @property
    def loss(self) -> float | None:
        """None when absent, unparsable or NaN (the selftest sends loss=nan:
        it has no loss, and 'nan < nan' must not read as 'did not decrease')."""
        try:
            v = float(self.extra["loss"])
        except (KeyError, ValueError):
            return None
        return None if math.isnan(v) else v

    @property
    def acc(self) -> float | None:
        """Window accuracy in [0, 1] from acc=<hits>/<n> (INTERFACE-419.md §3).
        Only that form: a bare number is what a truncated field looks like.
        None when absent, malformed, n == 0 or out of range; never raises."""
        hits, sep, n = self.extra.get("acc", "").partition("/")
        if not sep:
            return None
        try:
            v = int(hits) / int(n)
        except (ValueError, ArithmeticError):      # garbage, n == 0, int too big for a float
            return None
        return v if 0.0 <= v <= 1.0 else None

    def cycles(self, key: str) -> int | None:
        try:
            return int(self.extra[key])
        except (KeyError, ValueError):
            return None


def parse_wins(lines: list[str]) -> list[WinLine]:
    out = []
    for p in parse_tolerant(lines)[0]:
        if p["key"] != "win" or len(p["fields"]) < 4:
            continue
        try:
            nr, steps, us, cyc = (int(f) for f in p["fields"][:4])
        except ValueError:
            continue
        out.append(WinLine(nr, steps, us, cyc, _kv(p["fields"][4:])))
    return out


def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    n = len(xs)
    return (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2) if xs else float("nan")


def phase_cycles(wins: list[WinLine], steps: int, batch: int,
                 markers: dict[str, int]) -> dict[str, float]:
    """Median DWT cycles per OCCURRENCE of each marker, from the win lines:
    per-window sums divided by expected_occurrences(). Only names the
    firmware actually reported (window: always, from the positional field)."""
    out: dict[str, float] = {}
    if not wins:
        return out
    out[WINDOW_MARKER] = _median([float(w.cyc) for w in wins])
    for name in markers:
        key = PHASE_CYC_KEYS.get(name)
        if key is None:
            continue
        vals = [w.cycles(key) for w in wins]
        vals = [float(v) for v in vals if v is not None]
        if vals:
            out[name] = _median(vals) / expected_occurrences(name, steps, batch)
    return out


# -- serial ---------------------------------------------------------------

def drain(ser: serial.Serial, seconds: float = 0.3) -> int:
    """Discard buffered AND in-flight bytes. reset_input_buffer() alone only
    clears the host side at that instant; the probe's CDC bridge keeps
    delivering what it buffered while nobody was listening."""
    dropped = 0
    t_end = time.monotonic() + seconds
    while time.monotonic() < t_end:
        dropped += len(ser.read(4096))
    ser.reset_input_buffer()
    return dropped


class SerialUart:
    """UartSource over the probe's CDC bridge. Lines are collected by a
    background thread between start() and stop() so sampling and UART
    capture overlap exactly."""

    def __init__(self, port: str, baud: int = DEFAULT_BAUD):
        self.port, self.baud = port, baud
        self.ser: serial.Serial | None = None
        self._lines: list[str] = []
        self._t: list[float] = []          # wall clock per line of the last batch
        self._buf = b""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: Exception | None = None

    def __enter__(self) -> "SerialUart":
        # exclusive: TIOCEXCL, so a hand tool started mid-job is refused instead
        # of stealing bytes (seen 2026-09-06: the job died with 'multiple access
        # on port?'). The PPK2 side does the same in Ppk2Rig.open.
        self.ser = serial.Serial(self.port, self.baud, timeout=0.2, exclusive=True)
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.stop()
        finally:
            if self.ser is not None:
                self.ser.close()
                self.ser = None

    def drain(self) -> None:
        drain(self.ser)
        self._buf = b""

    def _pump(self, into: list[str]) -> None:
        chunk = self.ser.read(4096)
        if not chunk:
            return
        self._buf += chunk
        while b"\n" in self._buf:
            raw, self._buf = self._buf.split(b"\n", 1)
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                into.append(line)
                self._t.append(time.time())

    def stamps(self) -> list[float]:
        """Receive times (time.time()) of the lines the last read_for()/stop() returned."""
        return list(self._t)

    def read_for(self, seconds: float) -> list[str]:
        out: list[str] = []
        self._t = []
        t_end = time.monotonic() + seconds
        while time.monotonic() < t_end:
            self._pump(out)
        return out

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError("SerialUart.start() called while a reader is running; call stop() first")
        self._error = None
        self._lines = []
        self._t = []
        self._stop.clear()

        def run():
            try:
                while not self._stop.is_set():
                    self._pump(self._lines)
            except Exception as e:
                self._error = e

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def stop(self) -> list[str]:
        if self._thread is None:
            return []
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._thread = None
        if self._error is not None:
            err = self._error
            self._error = None
            raise RuntimeError(f"UART reader failed: {err}") from err
        return list(self._lines)
