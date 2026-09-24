"""UART records from the DUT (INTERFACE-419.md §3) and the serial reader."""
from __future__ import annotations

import dataclasses
import re
import threading
import time

import serial

DEFAULT_BAUD = 115200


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


NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,15}$")
_RESERVED = {"chan", "markers", "config"}


@dataclasses.dataclass(frozen=True)
class FirmwareSpec:
    """What the firmware says about itself. Neutral: channel names are labels,
    every other spec key=value is kept in `fields` for the profiles."""
    name: str
    chip: str
    sys_clk_khz: int
    dwt_cyccnt: bool
    channels: dict[int, str]       # channel number -> name
    fields: dict[str, str]         # every other spec key=value
    config: str | None = None      # firmware's config id (spec line), None if unreported

    def channel_of(self, name: str) -> int | None:
        return next((n for n, v in self.channels.items() if v == name), None)


def parse_channels(text: str) -> dict[int, str]:
    """'D0:window|D6:dataload' -> {0: 'window', 6: 'dataload'}. Names end up in
    CSV files: the pattern keeps spreadsheet formulas (=, +, -, @) out."""
    out: dict[int, str] = {}
    for item in text.split("|"):
        ch, sep, name = item.partition(":")
        if not sep or not ch.startswith("D") or not ch[1:].isdigit():
            raise SpecError(f"bad channel entry {item!r}")
        n = int(ch[1:])
        if not 0 <= n <= 7:
            raise SpecError(f"channel D{n} outside D0..D7")
        if not NAME_RE.match(name):
            raise SpecError(f"bad channel name {name!r} (want {NAME_RE.pattern})")
        if n in out or name in out.values():
            raise SpecError(f"duplicate channel or name in {text!r}")
        out[n] = name
    return out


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
    chan = s.get("chan", s.get("markers"))          # markers=: elfs before v0.3.0
    try:
        return FirmwareSpec(
            name=boot["fields"][0],
            chip=b["chip"],
            sys_clk_khz=int(b["sys_clk_khz"]),
            dwt_cyccnt=b.get("dwt_cyccnt") == "yes",
            channels=parse_channels(chan) if chan else {},
            fields={k: v for k, v in s.items() if k not in _RESERVED},
            config=s.get("config"),
        )
    except (KeyError, ValueError) as e:
        if isinstance(e, SpecError):
            raise
        raise SpecError(f"malformed banner: {e}: {boot['raw']} / {spec['raw']}") from None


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
