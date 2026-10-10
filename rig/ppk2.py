"""Thin wrapper around ppk2-api with this rig's safety rules.

Rule 1: The PPK2 output ALWAYS starts off and is only switched on
explicitly; the context manager switches it off again on every path.

Sampling (spec §6, §7.1): a dedicated fetch thread reads raw with
PPK2_API.get_data() and stamps every non-empty read immediately with
time.monotonic(); poll() decodes in the calling thread. PPK_Fetch from
PPK2_MP is deliberately NOT used: it only hands out data in 0.1 s blocks
without timestamps and silently discards everything older than 10 s.
"""
from __future__ import annotations

import contextlib
import logging
import queue
import threading
import time

import numpy as np
from ppk2_api.ppk2_api import PPK2_API, PPK2_MP

from . import devices
from .backends import Block, MeterError
from .signals import DT_S, SAMPLE_RATE_HZ, channel, edges, energy_mJ  # noqa: F401  (re-exported for drift.py / smoke_ppk2.py)

log = logging.getLogger(__name__)

SAMPLE_BYTES = 4          # one PPK2 sample: 32 bits little endian (ADC, range, logic)
FETCH_IDLE_S = 0.001      # pause of the fetch thread after an empty read
JOIN_S = 2.0              # upper bound for stopping the fetch thread


class _PPK2(PPK2_MP):
    """PPK2_MP without a destructor.

    PPK2_MP.__del__ calls stop_measuring(), which writes to the serial port.
    If the destructor runs after our close(), it writes to a closed port and
    the library logs an error on the root logger. In a measurement rig such a
    message is harmful: it looks like a real error and can mask one. Teardown
    belongs entirely in Ppk2Rig.close(), which does it deterministically and
    in the right order.
    """

    def __del__(self):
        pass


class Ppk2Rig:
    """Source-meter operation with the output guaranteed off at start."""

    def __init__(self, port: str | None = None, vdd_mv: int = 3300):
        self.port = port or devices.find_ppk2()
        self.vdd_mv = vdd_mv
        self.dev: PPK2_MP | None = None
        self._output_on = False
        # Fetch thread (start() .. stop()): it only reads bytes; decoding,
        # alignment and counting happen in poll() in the caller's thread.
        self._q: queue.Queue[tuple[float, bytes]] = queue.Queue()
        self._quit = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None
        self._carry = b""                 # partial sample from the last read
        self._n_total = 0                 # decoded samples since start()

    # -- lifecycle -------------------------------------------------------

    def open(self) -> "Ppk2Rig":
        self.dev = _PPK2(self.port, timeout=1, write_timeout=1, exclusive=True)
        try:
            self._drain()
            # Rule 1 first: the DUT may still be powered from an aborted
            # session. Everything after this (calibration data!) may fail
            # without the DUT staying on.
            self.dev.toggle_DUT_power("OFF")
            self._output_on = False
            self._read_modifiers()            # fetch calibration data from the device
            self.dev.use_source_meter()       # topology decision: source meter
            self.dev.toggle_DUT_power("OFF")  # rule 1: again after the topology switch
            self._output_on = False
            self.dev.set_source_voltage(self.vdd_mv)
        except BaseException:                 # KeyboardInterrupt too: no open port,
            self.close()                      # no powered DUT, no __exit__ needed
            raise
        return self

    def _drain(self) -> None:
        """Stop the device and flush the serial buffer.

        If a session aborts without reaching stop_measuring(), the PPK2 keeps
        streaming measurements. The next session then reads these binary
        bytes as metadata and dies of a UnicodeDecodeError. Hence: stop
        first, then throw away everything still in flight.
        """
        with contextlib.suppress(Exception):
            PPK2_MP.stop_measuring(self.dev)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            n = self.dev.ser.in_waiting
            if not n:
                break
            self.dev.ser.read(n)
            time.sleep(0.05)
        with contextlib.suppress(Exception):
            self.dev.ser.reset_input_buffer()

    def _read_modifiers(self, attempts: int = 3) -> None:
        """Read calibration data, flushing again if there is garbage in the buffer."""
        last = None
        for i in range(attempts):
            try:
                if self.dev.get_modifiers():
                    return
                last = RuntimeError("get_modifiers() returned nothing")
            except (UnicodeDecodeError, ValueError) as e:
                last = e
            self._drain()
            time.sleep(0.2)
        raise RuntimeError(
            f"calibration data of the PPK2 on {self.port} not readable "
            f"(after {attempts} attempts): {last}")

    def close(self) -> None:
        if self.dev is None:
            return
        # Order matters: first end our own fetch thread (otherwise it reads
        # from the port about to be closed) and stop sampling, then switch
        # the output off, then close the port.
        self._stop_fetch()
        with contextlib.suppress(Exception):
            self.dev.stop_measuring()
        try:
            self.dev.toggle_DUT_power("OFF")
        except Exception as e:                # noqa: BLE001 - teardown continues,
            # but this must not be silent: with a hand-started rig-run nobody
            # would otherwise notice that the DUT stays powered. _output_on stays as is.
            log.warning("PPK2 output OFF failed: %s -- DUT may still be powered", e)
        else:
            self._output_on = False
        with contextlib.suppress(Exception):
            self.dev.ser.close()
        self.dev = None

    def __enter__(self) -> "Ppk2Rig":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # -- output ----------------------------------------------------------

    @property
    def output_on(self) -> bool:
        return self._output_on

    def power_on(self) -> None:
        """Call ONLY after the user has explicitly given the go-ahead."""
        self.dev.toggle_DUT_power("ON")
        self._output_on = True

    def power_off(self) -> None:
        self.dev.toggle_DUT_power("OFF")
        self._output_on = False

    # -- sampling --------------------------------------------------------

    def start(self) -> None:
        """Start sampling and spin up our own fetch thread.

        Deliberately PPK2_API.start_measuring (only writes AVERAGE_START), not
        PPK2_MP.start_measuring: that would start PPK_Fetch, which competes
        with our thread for the same port. n_total counts from 0 from here on.
        """
        if self._thread is not None:
            raise RuntimeError("PPK2 sampling already started")
        with contextlib.suppress(Exception):
            self.dev.ser.reset_input_buffer()     # leftovers of an earlier measurement
        self._reset_stream()
        PPK2_API.start_measuring(self.dev)
        self._quit = threading.Event()
        self._thread = threading.Thread(
            target=self._fetch, args=(self.dev, self._q, self._quit),
            name="ppk2-fetch", daemon=True)
        self._thread.start()

    def _fetch(self, dev: PPK2_API, q: queue.Queue, quit_evt: threading.Event) -> None:
        """Fetch thread: raw reads, stamped right after the read.

        The queue is unbounded: the consumer polls every 20 ms, a stall is
        detected there (spec §5.1). Empty reads never end up in the queue.
        An exception (port gone, USB disconnected) is remembered and
        reported by poll() as MeterError.
        """
        try:
            while not quit_evt.is_set():
                buf = PPK2_API.get_data(dev)          # ser.read(in_waiting), does not block
                if buf:
                    q.put((time.monotonic(), buf))
                else:
                    time.sleep(FETCH_IDLE_S)
        except BaseException as e:                    # noqa: BLE001 - poll() reports it
            self._error = e

    def poll(self) -> list[Block]:
        """Everything read since the last call, decoded; does not block.

        One block per raw read. If the fetch thread has died, the data it
        read before still comes first; the next call without new data raises
        MeterError. Without a running measurement: [].
        """
        # Read the error BEFORE draining: whatever the thread read before
        # the error is then guaranteed to be in the queue already.
        err = self._error
        blocks: list[Block] = []
        while True:
            try:
                t_read, buf = self._q.get_nowait()
            except queue.Empty:
                break
            block = self._decode(t_read, buf)
            if block is not None:
                blocks.append(block)
        if err is not None and not blocks:
            raise MeterError(f"PPK2 fetch thread died: {err!r}") from err
        return blocks

    def _decode(self, t_read: float, buf: bytes) -> Block | None:
        """Decode one read, whole samples only.

        get_samples(b'') invents a sample from the empty buffer, and a
        remainder under 4 bytes (with the library's remembered remainder)
        also yields a bogus sample. Hence get_samples only gets 4-byte
        aligned, non-empty buffers; a partial sample waits in _carry for the
        next read.
        """
        data = self._carry + buf
        n = len(data) - len(data) % SAMPLE_BYTES
        self._carry = data[n:]
        if not n:
            return None
        cur, bits = self.dev.get_samples(data[:n])
        if not cur:
            return None
        self._n_total += len(cur)
        return Block(current_uA=np.asarray(cur, dtype=np.float32),
                     bits=np.asarray(bits, dtype=np.uint8),
                     t_read=t_read, n_total=self._n_total)

    def stop(self) -> None:
        """Stop sampling. Data not yet fetched is discarded."""
        self._stop_fetch()
        if self.dev is None:
            return
        PPK2_API.stop_measuring(self.dev)
        # After AVERAGE_STOP bytes may still be in flight; start() flushes
        # the port a second time before the next measurement.
        with contextlib.suppress(Exception):
            self.dev.ser.reset_input_buffer()
        self._reset_stream()

    def _stop_fetch(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._quit.set()
        thread.join(JOIN_S)
        if thread.is_alive():             # read() with in_waiting does not block; just to be safe
            log.warning("PPK2 fetch thread did not end within %.0f s", JOIN_S)
        self._thread = None

    def _reset_stream(self) -> None:
        """Discard a measurement's queue, alignment, counter and error."""
        self._q = queue.Queue()
        self._carry = b""
        self._n_total = 0
        self._error = None
        # The library's decoder remembers a partial sample; a remainder from
        # the last measurement would shift every following sample.
        self.dev.remainder = {"sequence": b"", "len": 0}

    def collect(self, seconds: float,
                grace_s: float = 1.0) -> tuple[np.ndarray, np.ndarray]:
        """Collects `seconds` of measurement time and returns (current_uA, digital_bits).

        Requires running sampling (start()); for the hand tools
        smoke_ppk2.py and drift.py. rig-run uses poll().

        Counting is in samples, not by wall clock: data arrives in reads of
        varying size, and stopping by wall clock would systematically lose
        the not-yet-fetched remainder.

        `grace_s` bounds the wait in case the device really loses samples;
        then a shorter array is returned instead of the call hanging.

        digital_bits is a uint8 array; bit n corresponds to PPK2 logic
        channel Dn. Both arrays have the same length and are equidistant
        with DT_S.
        """
        if self._thread is None:
            raise RuntimeError("collect() needs a running measurement: call start() first")
        target = int(round(seconds * SAMPLE_RATE_HZ))
        cur: list[np.ndarray] = []
        bits: list[np.ndarray] = []
        n = 0
        deadline = time.monotonic() + seconds + grace_s
        while n < target and time.monotonic() < deadline:
            blocks = self.poll()
            for b in blocks:
                cur.append(b.current_uA)
                bits.append(b.bits)
                n += len(b.current_uA)
            if not blocks:
                time.sleep(0.002)
        if not cur:
            return np.zeros(0, dtype=float), np.zeros(0, dtype=np.uint8)
        # Trim to the requested window length: the last block usually runs
        # past it, and an exact window is cleaner for the integrals than a
        # randomly long one.
        return (np.concatenate(cur)[:target].astype(float),
                np.concatenate(bits)[:target])
