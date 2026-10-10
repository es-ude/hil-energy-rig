"""Ppk2Rig without hardware: the safety rules and the streaming fetch.

Rule 1 of this rig is "the output starts off and ends off"; the paths that could
silently break it (a failed calibration read during open, a failed OFF during
close) are tested with a call-recording fake device.

The streaming tests (spec §6, §7.1) run the real ppk2_api decoder on a scripted
serial port: pyserial's Serial is replaced, so PPK2_API/_PPK2 construct normally
and get_data()/get_samples() are the library's own code.
"""
import collections
import logging
import threading
import time

import numpy as np
import ppk2_api.ppk2_api as ppk2_api_mod
import pytest

from rig import ppk2
from rig.backends import Block, MeterError


class FakeSer:
    def __init__(self):
        self.in_waiting = 0
        self.closed = False

    def read(self, n):                      # pragma: no cover - in_waiting is always 0
        return b""

    def reset_input_buffer(self):
        pass

    def close(self):
        self.closed = True


class FakeDev:
    """Records every call so the ORDER of open()'s steps can be asserted."""

    modifiers = True
    off_raises = False

    def __init__(self, *args, **kwargs):
        self.ser = FakeSer()
        self.calls = []

    def get_modifiers(self):
        self.calls.append("modifiers")
        return self.modifiers

    def use_source_meter(self):
        self.calls.append("source_meter")

    def set_source_voltage(self, mv):
        self.calls.append(("vdd", mv))

    def toggle_DUT_power(self, state):
        self.calls.append(("power", state))
        if state == "OFF" and self.off_raises:
            raise OSError("write failed: device gone")

    def start_measuring(self):
        self.calls.append("start")

    def stop_measuring(self):
        self.calls.append("stop")


@pytest.fixture
def fake(monkeypatch):
    made = []

    def factory(*args, **kwargs):
        dev = FakeDev(*args, **kwargs)
        made.append(dev)
        return dev

    monkeypatch.setattr(ppk2, "_PPK2", factory)
    return made


def test_open_switches_the_output_off_before_reading_calibration(fake):
    rig = ppk2.Ppk2Rig("/dev/fake").open()
    dev = fake[0]
    assert dev.calls.index(("power", "OFF")) < dev.calls.index("modifiers")
    assert rig.output_on is False
    rig.close()


def test_open_failure_powers_down_and_closes_the_port(fake):
    """A failed calibration read must not leave an already-powered DUT on: force_off
    is open().close(), and a failed __enter__ never reaches __exit__."""
    FakeDev.modifiers = None
    try:
        rig = ppk2.Ppk2Rig("/dev/fake")
        with pytest.raises(RuntimeError, match="calibration data"):
            rig.open()
    finally:
        FakeDev.modifiers = True
    dev = fake[0]
    assert ("power", "OFF") in dev.calls
    assert dev.ser.closed is True
    assert rig.dev is None


def test_close_reports_a_failed_output_off(fake, caplog):
    rig = ppk2.Ppk2Rig("/dev/fake").open()
    rig.power_on()
    assert rig.output_on is True
    fake[0].off_raises = True
    with caplog.at_level(logging.WARNING, logger="rig.ppk2"):
        rig.close()                          # teardown continues ...
    assert "OFF failed" in caplog.text       # ... but says so
    assert rig.output_on is True             # the DUT may still be powered
    assert rig.dev is None


# -- streaming fetch ------------------------------------------------------

AVERAGE_START = b"\x06"
AVERAGE_STOP = b"\x07"
POWER_OFF = b"\x0c\x00"


class ScriptSer:
    """Serial port replaying scripted reads in order.

    Each script item is one read: bytes (b"" = an empty read) or an exception
    the read raises. in_waiting announces the next item's length, exactly the
    pair PPK2_API.get_data() uses.
    """

    def __init__(self, *args, **kwargs):
        self.baudrate = None
        self._lock = threading.Lock()
        self._script = collections.deque()
        self.empty_reads = 0
        self.writes = []
        self.closed = False

    def feed(self, *items):
        with self._lock:
            self._script.extend(items)

    def pending(self) -> int:
        with self._lock:
            return len(self._script)

    @property
    def in_waiting(self):
        with self._lock:
            if not self._script:
                return 0
            item = self._script[0]
            return len(item) if isinstance(item, bytes) else 1

    def read(self, n):
        with self._lock:
            item = self._script.popleft() if self._script else b""
            if item == b"":
                self.empty_reads += 1
        if isinstance(item, BaseException):
            raise item
        return item

    def write(self, data):
        self.writes.append(bytes(data))

    def reset_input_buffer(self):
        pass

    def close(self):
        self.closed = True


def words(first: int, count: int) -> bytes:
    """Raw PPK2 samples: ADC bits 0..13, range bits 14..16, logic bits 24..31.
    Sample i carries logic byte i % 256, so bits identify the sample."""
    out = bytearray()
    for i in range(first, first + count):
        out += (((i % 256) << 24) | ((i % 5) << 14) | ((i * 37) % 16384)).to_bytes(4, "little")
    return bytes(out)


@pytest.fixture
def scripted(monkeypatch):
    """Patch pyserial so every PPK2_API built in the test gets a ScriptSer."""
    sers = []

    def serial_factory(*args, **kwargs):
        sers.append(ScriptSer())
        return sers[-1]

    monkeypatch.setattr(ppk2_api_mod.serial, "Serial", serial_factory)
    return sers


@pytest.fixture
def live(scripted):
    """A Ppk2Rig around a real _PPK2 on a scripted port, configured like open()
    leaves it (source meter, 3300 mV) without the calibration handshake."""
    dev = ppk2._PPK2("/dev/fake", timeout=1, write_timeout=1, exclusive=True)
    dev.use_source_meter()
    dev.set_source_voltage(3300)
    ser = scripted[0]
    ser.writes.clear()
    rig = ppk2.Ppk2Rig("/dev/fake")
    rig.dev = dev
    yield rig, ser, dev
    rig.close()                                # also stops a still running fetch thread


def reference(stream: bytes) -> tuple[np.ndarray, np.ndarray]:
    """The same bytes decoded in one call by a fresh decoder (needs `scripted`)."""
    ref = ppk2_api_mod.PPK2_API("/dev/ref")
    ref.use_source_meter()
    ref.set_source_voltage(3300)
    cur, bits = ref.get_samples(stream)
    return np.asarray(cur, dtype=np.float32), np.asarray(bits, dtype=np.uint8)


def poll_until(rig, n: int, timeout: float = 2.0) -> list[Block]:
    blocks: list[Block] = []
    deadline = time.monotonic() + timeout
    while sum(len(b.current_uA) for b in blocks) < n:
        assert time.monotonic() < deadline, f"only {sum(len(b.current_uA) for b in blocks)} of {n} samples"
        blocks += rig.poll()
        time.sleep(0.002)
    return blocks


def wait_consumed(ser, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while ser.pending():
        assert time.monotonic() < deadline, "fetch thread did not read the script"
        time.sleep(0.002)


def fetch_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "ppk2-fetch" and t.is_alive()]


def test_library_fabricates_a_sample_from_an_empty_buffer(scripted):
    """The fact behind 'empty reads are never decoded' (spec §6): if this starts
    failing, ppk2-api fixed it and the guard in Ppk2Rig._decode may be revisited."""
    ref = ppk2_api_mod.PPK2_API("/dev/ref")
    ref.set_source_voltage(3300)
    cur, bits = ref.get_samples(b"")
    assert len(cur) == 1 and len(bits) == 1


def test_start_uses_the_plain_api_and_no_library_fetcher(live):
    rig, ser, dev = live
    rig.start()
    assert ser.writes == [AVERAGE_START]
    assert dev._fetcher is None                # PPK2_MP's PPK_Fetch was never spawned
    assert len(fetch_threads()) == 1


def test_poll_never_decodes_empty_reads_and_matches_one_shot_decoding(live, scripted):
    rig, ser, dev = live
    seen = []
    real_get_samples = dev.get_samples

    def spy(buf):
        seen.append(bytes(buf))
        return real_get_samples(buf)

    dev.get_samples = spy
    stream = words(0, 300)                     # 1200 bytes
    rig.start()
    # empty reads between data, and reads that split samples (2 B, then 797 B, then 1 B)
    ser.feed(stream[:400], b"", b"", stream[400:402], b"", stream[402:1199], b"", stream[1199:])
    blocks = poll_until(rig, 300)
    wait_consumed(ser)

    assert ser.empty_reads >= 4                # the empty reads really happened
    assert seen and all(seen)                  # ... and none reached the decoder
    assert all(len(b) % 4 == 0 for b in seen)  # only whole samples
    cur = np.concatenate([b.current_uA for b in blocks])
    bits = np.concatenate([b.bits for b in blocks])
    assert len(cur) == len(bits) == 300        # not one fabricated sample per empty read
    ref_cur, ref_bits = reference(stream)
    assert cur.dtype == np.float32 and bits.dtype == np.uint8
    assert np.array_equal(cur, ref_cur)
    assert np.array_equal(bits, ref_bits)
    assert np.array_equal(bits, np.arange(300) % 256)


def test_blocks_carry_cumulative_counts_and_read_stamps(live):
    rig, ser, _ = live
    stream = words(0, 300)
    t_before = time.monotonic()
    rig.start()
    ser.feed(stream[:400], b"", stream[400:402], stream[402:1199], stream[1199:])
    blocks = poll_until(rig, 300)
    t_after = time.monotonic()

    # one block per read with whole samples: 100, then 2+797 B -> 199 (3 B carried),
    # then 3+1 B -> 1; the 2-byte read alone yields no block
    assert [b.n_total for b in blocks] == [100, 299, 300]
    prev = 0
    for b in blocks:
        assert b.n_total - prev == len(b.current_uA) == len(b.bits)
        prev = b.n_total
    stamps = [b.t_read for b in blocks]
    assert stamps == sorted(stamps)
    assert t_before <= stamps[0] and stamps[-1] <= t_after


def test_fetch_thread_death_delivers_what_was_read_then_raises(live):
    rig, ser, _ = live
    rig.start()
    ser.feed(words(0, 50), OSError("device gone"))
    blocks = poll_until(rig, 50)               # data read before the failure is not lost
    assert blocks[-1].n_total == 50
    deadline = time.monotonic() + 2.0
    with pytest.raises(MeterError, match="device gone") as exc:
        while True:
            assert time.monotonic() < deadline, "poll() never reported the dead thread"
            rig.poll()
            time.sleep(0.002)
    assert isinstance(exc.value.__cause__, OSError)
    assert not fetch_threads()
    rig.stop()                                 # cleanup path: no second exception
    assert ser.writes[-1] == AVERAGE_STOP
    assert rig.poll() == []


def test_stop_discards_undelivered_data_and_restart_counts_from_zero(live):
    rig, ser, _ = live
    rig.start()
    ser.feed(words(0, 100), words(100, 1)[:2])  # one full read and half a sample
    wait_consumed(ser)
    rig.stop()                                 # joins the thread: everything read is queued
    assert ser.writes == [AVERAGE_START, AVERAGE_STOP]
    assert not fetch_threads()
    assert rig.poll() == []                    # queued reads were discarded

    rig.start()                                # no stale half sample, no stale count
    ser.feed(words(200, 10))
    blocks = poll_until(rig, 10)
    assert [b.n_total for b in blocks] == [10]
    assert np.array_equal(blocks[0].bits, np.arange(200, 210) % 256)


def test_poll_before_start_is_empty_and_double_start_raises(live):
    rig, _, _ = live
    assert rig.poll() == []
    rig.start()
    with pytest.raises(RuntimeError, match="already started"):
        rig.start()
    assert len(fetch_threads()) == 1


def test_close_stops_the_fetch_thread_before_the_port_closes(live):
    rig, ser, _ = live
    rig.start()
    ser.feed(words(0, 20))
    rig.close()
    assert not fetch_threads()
    assert ser.closed is True
    assert ser.writes.index(AVERAGE_STOP) < ser.writes.index(POWER_OFF)   # sampling stops, then rule 1
    assert rig.dev is None


def test_collect_counts_samples_and_trims_to_the_window(live):
    rig, ser, _ = live
    rig.start()
    stream = words(0, 250)
    ser.feed(stream[:400], b"", stream[400:800], stream[800:])
    cur, bits = rig.collect(0.002)             # 200 samples at 100 kS/s
    assert len(cur) == len(bits) == 200
    assert cur.dtype == np.float64             # hand tools keep float64 as before
    assert np.array_equal(cur, reference(stream)[0][:200].astype(float))
    assert np.array_equal(bits, np.arange(200) % 256)


def test_collect_returns_short_when_samples_are_missing(live):
    rig, ser, _ = live
    rig.start()
    ser.feed(words(0, 50))
    t0 = time.monotonic()
    cur, bits = rig.collect(0.002, grace_s=0.05)
    assert len(cur) == len(bits) == 50
    assert time.monotonic() - t0 < 1.0


def test_collect_without_start_raises(live):
    rig, _, _ = live
    with pytest.raises(RuntimeError, match="start"):
        rig.collect(0.001)
