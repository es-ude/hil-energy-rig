import pathlib
import subprocess
import sys

import numpy as np
import pytest
from numpy.lib import format as npy_format

from rig.trace import HEADER_LEN, TRACE_FILES, TraceWriter, _header, open_trace

REPO = pathlib.Path(__file__).resolve().parents[1]


def _blocks(seed=0, sizes=(1000, 1, 2500, 7)):
    rng = np.random.default_rng(seed)
    return [(rng.uniform(0, 5e4, k).astype(np.float32),
             rng.integers(0, 256, k, dtype=np.uint8)) for k in sizes]


def _header_len(path):
    with path.open("rb") as fh:
        npy_format.read_magic(fh)
        npy_format.read_array_header_1_0(fh)
        return fh.tell()


def test_header_has_fixed_length_up_to_12_digits():
    for dt in (np.dtype("<f4"), np.dtype("|u1")):
        assert len(_header(dt, 0)) == len(_header(dt, 10**12 - 1)) == HEADER_LEN
    with pytest.raises(ValueError):
        _header(np.dtype("<f4"), 10**12)


def test_new_writer_files_are_valid_empty_arrays(tmp_path):
    w = TraceWriter(tmp_path)
    for name, dt in zip(TRACE_FILES, ("<f4", "|u1")):
        p = tmp_path / name
        assert p.stat().st_size == HEADER_LEN
        a = np.load(p)
        assert a.shape == (0,) and a.dtype == np.dtype(dt)
    w.close()


def test_close_rewrites_header_and_np_load_matches(tmp_path):
    blocks = _blocks()
    w = TraceWriter(tmp_path)
    for c, b in blocks:
        w.append(c, b)
    assert w.n == 3508
    w.close()
    cur = np.load(tmp_path / TRACE_FILES[0])
    bits = np.load(tmp_path / TRACE_FILES[1])
    np.testing.assert_array_equal(cur, np.concatenate([c for c, _ in blocks]))
    np.testing.assert_array_equal(bits, np.concatenate([b for _, b in blocks]))
    assert cur.dtype == np.float32 and bits.dtype == np.uint8
    for name in TRACE_FILES:
        assert _header_len(tmp_path / name) == HEADER_LEN
    assert (tmp_path / TRACE_FILES[0]).stat().st_size == HEADER_LEN + 4 * 3508
    c2, b2, notes = open_trace(tmp_path)
    assert notes == []
    np.testing.assert_array_equal(c2, cur)
    np.testing.assert_array_equal(b2, bits)


def test_append_converts_dtypes(tmp_path):
    w = TraceWriter(tmp_path)
    w.append(np.array([1.5, 2.5]), np.array([3, 255]))     # float64, int64
    w.close()
    assert np.load(tmp_path / TRACE_FILES[0]).tolist() == [1.5, 2.5]
    assert np.load(tmp_path / TRACE_FILES[1]).tolist() == [3, 255]


def test_append_rejects_length_mismatch_without_writing(tmp_path):
    w = TraceWriter(tmp_path)
    with pytest.raises(ValueError, match="differ"):
        w.append(np.zeros(3, np.float32), np.zeros(2, np.uint8))
    assert w.n == 0
    assert (tmp_path / TRACE_FILES[0]).stat().st_size == HEADER_LEN
    w.close()


def test_truncate_then_append(tmp_path):
    (c1, b1), (c2, b2) = _blocks(sizes=(1000, 100))
    w = TraceWriter(tmp_path)
    w.append(c1, b1)
    w.truncate(600)
    assert w.n == 600
    w.append(c2, b2)
    w.close()
    np.testing.assert_array_equal(np.load(tmp_path / TRACE_FILES[0]),
                                  np.concatenate([c1[:600], c2]))
    np.testing.assert_array_equal(np.load(tmp_path / TRACE_FILES[1]),
                                  np.concatenate([b1[:600], b2]))


def test_truncate_bounds(tmp_path):
    w = TraceWriter(tmp_path)
    w.append(np.zeros(10, np.float32), np.zeros(10, np.uint8))
    with pytest.raises(ValueError):
        w.truncate(11)
    with pytest.raises(ValueError):
        w.truncate(-1)
    w.truncate(0)
    w.close()
    assert np.load(tmp_path / TRACE_FILES[0]).shape == (0,)
    c, b, notes = open_trace(tmp_path)
    assert len(c) == len(b) == 0 and notes == []


def test_close_is_idempotent_and_final(tmp_path):
    w = TraceWriter(tmp_path)
    w.append(np.ones(5, np.float32), np.ones(5, np.uint8))
    w.close()
    w.close()
    with pytest.raises(ValueError, match="closed"):
        w.append(np.ones(1, np.float32), np.ones(1, np.uint8))
    with pytest.raises(ValueError, match="closed"):
        w.truncate(0)
    assert np.load(tmp_path / TRACE_FILES[0]).shape == (5,)


def test_failed_write_poisons_writer_and_close_cuts_back(tmp_path):
    """ENOSPC on the bits file after the current block went out: n stays at the
    last complete block, close() drops the half-written one."""
    w = TraceWriter(tmp_path)
    w.append(np.ones(10, np.float32), np.ones(10, np.uint8))

    class Full:
        def __init__(self, fh):
            self.fh = fh

        def write(self, data):
            raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self.fh, name)

    w._files[1] = Full(w._files[1])
    with pytest.raises(OSError):
        w.append(np.full(4, 2, np.float32), np.full(4, 2, np.uint8))
    assert w.n == 10
    with pytest.raises(ValueError, match="failed earlier"):
        w.append(np.ones(1, np.float32), np.ones(1, np.uint8))
    w._files[1] = w._files[1].fh
    w.close()
    cur = np.load(tmp_path / TRACE_FILES[0])
    assert cur.tolist() == [1.0] * 10
    assert np.load(tmp_path / TRACE_FILES[1]).shape == (10,)


def test_failed_truncate_never_lets_close_grow_a_file(tmp_path):
    """truncate() cut file 0, then file 1 failed: n is still the old length.
    close() must cut both to the prefix both files still hold, never extend
    file 0 with zeros to the old n (open_trace would then see consistent
    lengths and the zeros as samples)."""
    w = TraceWriter(tmp_path)
    w.append(np.arange(100, dtype=np.float32), np.full(100, 3, np.uint8))

    class FailOnce:
        def __init__(self, fh):
            self.fh, self.failed = fh, False

        def truncate(self, size):
            if not self.failed:
                self.failed = True
                raise OSError(5, "Input/output error")
            return self.fh.truncate(size)

        def __getattr__(self, name):
            return getattr(self.fh, name)

    w._files[1] = FailOnce(w._files[1])
    with pytest.raises(OSError):
        w.truncate(40)
    assert w.n == 100
    w.close()
    cur, bits, notes = open_trace(tmp_path)
    assert notes == []
    assert cur.tolist() == list(range(40)) and bits.tolist() == [3] * 40
    assert np.load(tmp_path / TRACE_FILES[0]).shape == (40,)


def test_unclosed_trace_is_readable_by_size(tmp_path):
    blocks = _blocks(seed=4)
    w = TraceWriter(tmp_path)
    for c, b in blocks:
        w.append(c, b)
    # no close(): header still says 0 samples
    cur, bits, notes = open_trace(tmp_path)
    np.testing.assert_array_equal(cur, np.concatenate([c for c, _ in blocks]))
    np.testing.assert_array_equal(bits, np.concatenate([b for _, b in blocks]))
    assert len(notes) == 2
    assert all("header says 0 samples, file holds 3508" in n for n in notes)
    with pytest.raises(ValueError):
        cur[0] = 1.0                                         # read-only memmap
    w.close()


def test_readable_after_sigkill(tmp_path):
    """A real SIGKILL between appends: nothing but the OS has the data."""
    code = (
        "import os, signal, sys, numpy as np\n"
        "from rig.trace import TraceWriter\n"
        "w = TraceWriter(sys.argv[1])\n"
        "for k in range(3):\n"
        "    w.append(np.arange(1000, dtype=np.float32) + k * 1000,\n"
        "             np.full(1000, k, np.uint8))\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=REPO, timeout=60)
    assert proc.returncode == -9
    cur, bits, notes = open_trace(tmp_path)
    np.testing.assert_array_equal(cur, np.arange(3000, dtype=np.float32))
    np.testing.assert_array_equal(bits, np.repeat(np.arange(3, dtype=np.uint8), 1000))
    assert any("header says 0 samples" in n for n in notes)


def test_open_trace_uses_shorter_file_and_notes_stray_bytes(tmp_path):
    w = TraceWriter(tmp_path)
    w.append(np.arange(100, dtype=np.float32), np.arange(100, dtype=np.uint8))
    w.close()
    with (tmp_path / TRACE_FILES[0]).open("ab") as fh:     # half a float, as a kill mid-write
        fh.write(b"\x00\x00")
    with (tmp_path / TRACE_FILES[1]).open("ab") as fh:     # 5 extra bits samples
        fh.write(bytes(5))
    cur, bits, notes = open_trace(tmp_path)
    assert len(cur) == len(bits) == 100
    assert any("trace_current_uA.npy" in n and "2 stray bytes" in n for n in notes)
    assert any("trace_bits.npy: header says 100 samples, file holds 105" in n for n in notes)
    assert any("length mismatch" in n and "using 100" in n for n in notes)


def test_open_trace_rejects_foreign_dtype(tmp_path):
    np.save(tmp_path / TRACE_FILES[0], np.zeros(4, np.float64))
    np.save(tmp_path / TRACE_FILES[1], np.zeros(4, np.uint8))
    with pytest.raises(ValueError, match="<f4"):
        open_trace(tmp_path)


def test_open_trace_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        open_trace(tmp_path)
