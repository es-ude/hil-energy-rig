"""UART records from the DUT (INTERFACE.md §3) and the serial reader."""
from __future__ import annotations

import collections
import dataclasses
import threading
import time

import serial

DEFAULT_BAUD = 115200
CONTROL_START = "!rig,start"
CONTROL_END = "!rig,end"
# A line longer than this many bytes (without newline) is cut: memory stays
# bounded when a crashed DUT or a baud mismatch never sends '\n'.
MAX_LINE_BYTES = 4096
CUT_MARKER = " [cut]"        # ends every cut piece: never equal to a control word
CUT_PREFIX = "[cut] "        # starts the continuation pieces of a cut line


class SpecError(ValueError):
    pass


def clean(line: str) -> str:
    """Drop control characters: the first byte after power-on often flips."""
    return "".join(c for c in line if c.isprintable()).strip()


def control_event(line: str) -> str | None:
    """'start' / 'end' iff the cleaned line is exactly a control word (spec §4.1).
    'x!rig,start', '!rig,start,1', '!RIG,START' are ordinary output."""
    c = clean(line)
    if c == CONTROL_START:
        return "start"
    if c == CONTROL_END:
        return "end"
    return None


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


def _kv_unique(fields: list[str], raw: str) -> dict[str, str]:
    """_kv for a banner record: a key given twice is an error. extra_boot /
    extra_spec could otherwise override what the library emits (the last
    value would win: 'signals=none' after 'signals=0' hides a driven signal)."""
    seen: set[str] = set()
    for k, sep, _ in (f.partition("=") for f in fields):
        if not sep:
            continue
        if k in seen:
            raise SpecError(f"duplicate key {k}= in the banner: {raw}")
        seen.add(k)
    return _kv(fields)


_RESERVED = {"signals", "config", "chan", "markers"}


@dataclasses.dataclass(frozen=True)
class FirmwareSpec:
    """What the firmware says about itself. Signals are numbers only; the host
    names signal n 'signal n'. Every other spec key=value is kept in `fields`."""
    name: str
    chip: str
    sys_clk_khz: int
    dwt_cyccnt: bool
    signals: frozenset[int]        # signals the firmware drives; empty for signals=none
    fields: dict[str, str]         # every other spec key=value
    config: str                    # firmware's config id (spec line, mandatory)


def _parse_signals(text: str) -> frozenset[int]:
    """'0|1|4' -> {0, 1, 4}; 'none' -> {} (pure power capture)."""
    if text == "none":
        return frozenset()
    out: set[int] = set()
    for item in text.split("|"):
        if not item.isdigit() or not 0 <= int(item) <= 7:
            raise SpecError(f"bad signal {item!r} in signals={text} (want 0..7 or 'none')")
        n = int(item)
        if n in out:
            raise SpecError(f"duplicate signal {n} in signals={text}")
        out.add(n)
    return frozenset(out)


ERR_RECORD = "err,signals,"     # rig_init's refusal: err,signals,<reason>


def is_boot_record(line: str) -> bool:
    """True iff the line has the shape parse_banner reads from a boot record:
    boot,<name>,...,chip=<c>,sys_clk_khz=<int>. Other lines starting with
    'boot,' are application output (only '!rig,' lines are reserved)."""
    parsed, _ = parse_tolerant([line])
    if not parsed or parsed[0]["key"] != "boot" or not parsed[0]["fields"][0]:
        return False
    b = _kv(parsed[0]["fields"][1:])
    if "chip" not in b:
        return False
    try:
        int(b.get("sys_clk_khz", ""))
    except ValueError:
        return False
    return True


def parse_banner(lines: list[str]) -> FirmwareSpec:
    """Firmware self-description: the LAST boot record and the 'spec' after it.
    A 'boot,...' line without the record's shape (is_boot_record) is
    application output, e.g. 'boot,stage2' after the banner; only when no line
    has the shape is the last 'boot' line parsed, for its error message."""
    parsed, _ = parse_tolerant(lines)
    boot_idx = [i for i, p in enumerate(parsed) if p["key"] == "boot"]
    if not boot_idx:
        raise SpecError("no 'boot' line from the firmware")
    shaped = [i for i in boot_idx if is_boot_record(parsed[i]["raw"])]
    i = (shaped or boot_idx)[-1]
    boot = parsed[i]
    spec = next((p for p in parsed[i + 1:] if p["key"] in ("spec", "err")), None)
    if spec is None:
        raise SpecError("no 'spec' line after the last 'boot' line")
    if spec["key"] == "err":                        # rig_init refused its config
        raise SpecError(f"firmware reports an invalid config: {spec['raw']}")
    b = _kv_unique(boot["fields"][1:], boot["raw"])
    s = _kv_unique(spec["fields"], spec["raw"])
    if "signals" not in s:
        if "chan" in s or "markers" in s:
            raise SpecError("firmware built against an older rig_marker; rebuild "
                            f"(spec line has chan=/markers= but no signals=: {spec['raw']})")
        raise SpecError(f"no signals= in the spec line: {spec['raw']}")
    if "config" not in s:
        raise SpecError(f"no config= in the spec line: {spec['raw']}")
    try:
        return FirmwareSpec(
            name=boot["fields"][0],
            chip=b["chip"],
            sys_clk_khz=int(b["sys_clk_khz"]),
            dwt_cyccnt=b.get("dwt_cyccnt") == "yes",
            signals=_parse_signals(s["signals"]),
            fields={k: v for k, v in s.items() if k not in _RESERVED},
            config=s["config"],
        )
    except (KeyError, ValueError) as e:
        if isinstance(e, SpecError):
            raise
        raise SpecError(f"malformed banner: {e}: {boot['raw']} / {spec['raw']}") from None


# -- serial ---------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class UartLine:
    text: str
    t_mono: float        # time.monotonic() when the line's terminating newline was read
                         # (cut piece: the read that pushed it over MAX_LINE_BYTES)
    t_wall: float        # time.time() at the same moment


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
    """UartSource over the probe's CDC bridge. One reader thread per job
    (start() .. stop()) stamps every line when its newline arrives; the job
    thread takes them with poll()."""

    def __init__(self, port: str, baud: int = DEFAULT_BAUD):
        self.port, self.baud = port, baud
        self.ser: serial.Serial | None = None
        self._q: collections.deque[UartLine] = collections.deque()
        self._buf = b""                    # never more than MAX_LINE_BYTES between reads
        self._cont = False                 # the next piece continues a cut line
        self._t_last = (0.0, 0.0)          # stamps of the last read that delivered bytes
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: Exception | None = None

    def __enter__(self) -> "SerialUart":
        # exclusive: pyserial takes an advisory exclusive lock (flock), so a
        # cooperating tool started mid-job (rig-run, uart_collect.py) is refused
        # instead of stealing bytes (seen 2026-09-06: the job died with
        # 'multiple access on port?'); a reader that opens the port without the
        # lock is not stopped. The PPK2 side does the same in Ppk2Rig.open.
        # timeout=0.01: a read returns at most 10 ms after the last byte, so a
        # line is stamped close to its arrival (0.2 s stamped up to 200 ms late).
        self.ser = serial.Serial(self.port, self.baud, timeout=0.01, exclusive=True)
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.stop()
        finally:
            if self.ser is not None:
                self.ser.close()
                self.ser = None

    def drain(self) -> None:
        """Stale CDC bytes out, before the reader runs (it would stamp them)."""
        if self._thread is not None:
            raise RuntimeError("SerialUart.drain() called while the reader runs")
        drain(self.ser)
        self._buf = b""
        self._cont = False

    def _read_once(self) -> None:
        # max(1, in_waiting): returns what is there at once, or blocks for at
        # most `timeout` waiting for the first byte. Never waits for 4096 bytes.
        chunk = self.ser.read(max(1, self.ser.in_waiting))
        if not chunk:
            return
        t_mono, t_wall = time.monotonic(), time.time()   # right after the read
        self._t_last = (t_mono, t_wall)
        self._buf += chunk
        self._split(t_mono, t_wall)

    def _split(self, t_mono: float, t_wall: float) -> None:
        """Push every complete line; cut the buffer into MAX_LINE_BYTES pieces
        while no newline comes within MAX_LINE_BYTES. Leaves at most
        MAX_LINE_BYTES bytes behind."""
        buf, pos = self._buf, 0
        while True:
            i = buf.find(b"\n", pos, pos + MAX_LINE_BYTES + 1)
            if i >= 0:
                self._push(buf[pos:i], t_mono, t_wall)
                pos = i + 1
            elif len(buf) - pos > MAX_LINE_BYTES:
                self._push(buf[pos:pos + MAX_LINE_BYTES], t_mono, t_wall, cut=True)
                pos += MAX_LINE_BYTES
            else:
                break
        self._buf = buf[pos:]

    def _push(self, raw: bytes, t_mono: float, t_wall: float, cut: bool = False) -> None:
        text = raw.decode("utf-8", errors="replace").strip()
        cont, self._cont = self._cont, cut
        if cut:
            text += CUT_MARKER
        elif not clean(text):              # the records' leading \r\n gives empty lines
            return
        if cont:                           # rest of a cut line: never a full line, never an event
            text = CUT_PREFIX + text
        self._q.append(UartLine(text, t_mono, t_wall))

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("SerialUart.start() called while a reader is running; call stop() first")
        if self.ser is None:
            raise RuntimeError("SerialUart.start() before the port was opened")
        self._error = None
        self._q.clear()
        self._stop.clear()

        def run():
            try:
                while not self._stop.is_set():
                    self._read_once()
            except Exception as e:
                self._error = e

        self._thread = threading.Thread(target=run, name="uart-reader", daemon=True)
        self._thread.start()

    def _take(self) -> list[UartLine]:
        out = []
        while self._q:
            out.append(self._q.popleft())
        return out

    def poll(self) -> list[UartLine]:
        """Lines completed since the last poll, oldest first. Raises once the
        reader thread died; the lines it read before are left for stop()."""
        if self._error is not None:
            err = self._error
            raise RuntimeError(f"UART reader failed: {err}") from err
        return self._take()

    def stop(self) -> list[UartLine]:
        """Join the reader and return the lines poll() has not returned yet,
        an unterminated last line included (stamped at its last read, cut like
        any other line). Never raises for a reader failure: poll() reports it,
        cleanup must not."""
        if self._thread is None:
            return []
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._thread = None
        if self._buf:
            self._split(*self._t_last)
            if self._buf:
                raw, self._buf = self._buf, b""
                self._push(raw, *self._t_last)
        self._cont = False
        return self._take()
