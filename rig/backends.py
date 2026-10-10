"""Device layer behind an interface (spec §7): real hardware or a fake."""
from __future__ import annotations

import dataclasses
import pathlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

import numpy as np

from .registry import RigEntry

if TYPE_CHECKING:                        # no import cycle, no runtime dependency on the reader
    from .uart import UartLine


class FlashError(RuntimeError):
    pass


class MeterError(RuntimeError):
    """The meter stopped delivering (its fetch thread died); the job takes the error path."""


@dataclasses.dataclass(frozen=True)
class Block:
    """One raw meter read, decoded. Equal-length arrays, equidistant with DT_S."""

    current_uA: np.ndarray   # float32
    bits: np.ndarray         # uint8, bit n = signal n
    t_read: float            # time.monotonic() right after the raw read
    n_total: int             # cumulative samples since start(), including this block


class Meter(Protocol):
    def __enter__(self) -> "Meter": ...
    def __exit__(self, *exc) -> None: ...
    def power_on(self) -> None: ...
    def power_off(self) -> None: ...
    def start(self) -> None: ...
    def poll(self) -> list[Block]: ...     # non-blocking; raises MeterError if the fetch thread died
    def stop(self) -> None: ...            # discards undelivered data
    def collect(self, seconds: float) -> tuple[np.ndarray, np.ndarray]: ...   # hand tools


class Flasher(Protocol):
    # budget_s: wall time for the whole step incl. retries (rig-run passes
    # min(OPENOCD_MAX_S, what timeout_s has left)); pump: called every POLL_S
    # while openocd runs and may raise -- openocd is killed then.
    def detect(self, budget_s: float, pump: Callable[[], None] | None) -> str: ...
    def program(self, elf: pathlib.Path, budget_s: float,
                pump: Callable[[], None] | None) -> None: ...


class UartSource(Protocol):
    def __enter__(self) -> "UartSource": ...
    def __exit__(self, *exc) -> None: ...
    def drain(self) -> None: ...
    def start(self) -> None: ...             # once per job
    def poll(self) -> list[UartLine]: ...    # raises if the reader thread failed
    def stop(self) -> list[UartLine]: ...    # remaining lines; joins the thread


class Backend(Protocol):
    name: str

    def health(self, entry: RigEntry) -> str | None: ...
    def force_off(self, entry: RigEntry) -> None: ...
    def meter(self, entry: RigEntry) -> Meter: ...
    def flasher(self, entry: RigEntry) -> Flasher: ...
    def uart(self, entry: RigEntry) -> UartSource: ...


def get_backend(entry: RigEntry) -> Backend:
    if entry.backend == "fake":
        from .fake import FakeBackend
        return FakeBackend()
    from .hw import Ppk2Backend          # imports ppk2_api/pyserial lazily
    return Ppk2Backend()
