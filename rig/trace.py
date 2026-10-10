"""Span trace streamed to disk as two .npy files (spec §5.3, §8).

The writer starts each file with a fixed-length .npy v1.0 header (shape
(0,)), appends raw samples and rewrites the header with the final length on
close(). The header never changes size, so the rewrite is a plain overwrite
in place. A process killed before close() leaves files whose header still says
0 samples; open_trace() therefore takes the length from the file size, not
from the header.
"""
from __future__ import annotations

import os
import pathlib

import numpy as np
from numpy.lib import format as npy_format

TRACE_FILES = ("trace_current_uA.npy", "trace_bits.npy")
_DTYPES = (np.dtype("<f4"), np.dtype("|u1"))

# magic (6) + version (2) + header length (2) + dict, padded with spaces and a
# final newline to a multiple of 64 bytes as numpy writes it. 128 bytes hold
# the dict with a 12-digit length; a 4 h span is 1.44e9 samples (10 digits).
HEADER_LEN = 128
MAX_SAMPLES = 10**12 - 1


def _header(dtype: np.dtype, n: int) -> bytes:
    if not 0 <= n <= MAX_SAMPLES:
        raise ValueError(f"trace length {n} does not fit the fixed .npy header")
    d = "{'descr': %r, 'fortran_order': False, 'shape': (%d,), }" % (dtype.str, n)
    body = d.encode("latin1")
    pad = HEADER_LEN - len(npy_format.MAGIC_PREFIX) - 2 - 2 - len(body) - 1
    hdr = (npy_format.MAGIC_PREFIX + bytes([1, 0])
           + (HEADER_LEN - 10).to_bytes(2, "little") + body + b" " * pad + b"\n")
    assert len(hdr) == HEADER_LEN
    return hdr


class TraceWriter:
    """Append-only writer for the span. Not thread-safe: rig-run's state
    machine is its only user. Files are unbuffered: every append is in the OS
    when it returns, so a SIGKILL right after still leaves the samples."""

    def __init__(self, res_dir: pathlib.Path):
        self.n = 0
        self._closed = False
        self._failed: BaseException | None = None
        self._files = []
        try:
            for name, dt in zip(TRACE_FILES, _DTYPES):
                fh = (pathlib.Path(res_dir) / name).open("wb", buffering=0)
                self._files.append(fh)
                _write_all(fh, _header(dt, 0))
        except BaseException:
            for fh in self._files:
                fh.close()
            raise

    def _check(self) -> None:
        if self._closed:
            raise ValueError("trace writer is closed")
        if self._failed is not None:
            raise ValueError(f"trace writer failed earlier: {self._failed}")

    def append(self, cur: np.ndarray, bits: np.ndarray) -> None:
        """Append one block. On an OSError (ENOSPC) the writer refuses further
        writes; n stays at the samples completely written to both files and
        close() cuts a half-written block away."""
        self._check()
        c = np.ascontiguousarray(cur, dtype=_DTYPES[0]).reshape(-1)
        b = np.ascontiguousarray(bits, dtype=_DTYPES[1]).reshape(-1)
        if len(c) != len(b):
            raise ValueError(f"current and bits differ in length: {len(c)} != {len(b)}")
        if not len(c):
            return
        if self.n + len(c) > MAX_SAMPLES:
            raise ValueError(f"trace longer than {MAX_SAMPLES} samples")
        try:
            for fh, arr in zip(self._files, (c, b)):
                _write_all(fh, memoryview(arr).cast("B"))
        except BaseException as exc:
            self._failed = exc
            raise
        self.n += len(c)

    def truncate(self, n: int) -> None:
        """Cut the trace back to its first n samples (the end cut)."""
        self._check()
        if not 0 <= n <= self.n:
            raise ValueError(f"cannot truncate a {self.n}-sample trace to {n}")
        try:
            for fh, dt in zip(self._files, _DTYPES):
                fh.truncate(HEADER_LEN + n * dt.itemsize)
                fh.seek(0, os.SEEK_END)        # truncate() does not move the position
        except BaseException as exc:
            self._failed = exc
            raise
        self.n = n

    def close(self) -> None:
        """Cut both files to n and rewrite the headers with the final length.
        Never grows a file: after a partly failed truncate() one file may hold
        fewer than n samples, so both are cut to the prefix both still hold.
        Idempotent; both files are closed even if one fails, the first error
        is raised."""
        if self._closed:
            return
        self._closed = True
        first: BaseException | None = None
        for fh, dt in zip(self._files, _DTYPES):
            try:
                held = (os.fstat(fh.fileno()).st_size - HEADER_LEN) // dt.itemsize
                self.n = max(0, min(self.n, held))
            except BaseException as exc:
                first = first or exc
        for fh, dt in zip(self._files, _DTYPES):
            try:
                fh.truncate(HEADER_LEN + self.n * dt.itemsize)
                fh.seek(0)
                _write_all(fh, _header(dt, self.n))
            except BaseException as exc:
                first = first or exc
            finally:
                try:
                    fh.close()
                except BaseException as exc:
                    first = first or exc
        if first is not None:
            raise first


def _write_all(fh, data) -> None:
    """Unbuffered writes may be short; loop until everything is written."""
    mv = memoryview(data)
    while mv:
        mv = mv[fh.write(mv):]


def _read_one(path: pathlib.Path, want: np.dtype) -> tuple[int, int, int, int]:
    """(header_len, header length in samples, samples by size, stray bytes)."""
    with path.open("rb") as fh:
        version = npy_format.read_magic(fh)
        if version == (1, 0):
            shape, _fortran, dtype = npy_format.read_array_header_1_0(fh)
        elif version == (2, 0):
            shape, _fortran, dtype = npy_format.read_array_header_2_0(fh)
        else:
            raise ValueError(f"{path.name}: unsupported .npy version {version}")
        header_len = fh.tell()
    if dtype != want or len(shape) != 1:
        raise ValueError(f"{path.name}: expected a 1-D {want.str} array, "
                         f"header says {dtype.str} {shape}")
    data = path.stat().st_size - header_len
    return header_len, shape[0], data // want.itemsize, data % want.itemsize


def open_trace(res_dir: pathlib.Path) -> tuple[np.ndarray, np.ndarray, list[str]]:
    """Read-only memmaps of current (µA) and bits, length taken from the file
    sizes (the shorter file wins), plus notes on anything that disagreed."""
    res_dir = pathlib.Path(res_dir)
    notes: list[str] = []
    info = []
    for name, dt in zip(TRACE_FILES, _DTYPES):
        header_len, n_hdr, n_size, stray = _read_one(res_dir / name, dt)
        if n_hdr != n_size or stray:
            notes.append(f"{name}: header says {n_hdr} samples, file holds {n_size}"
                         + (f" plus {stray} stray bytes" if stray else "")
                         + " (not finalized; process killed?)")
        info.append((header_len, n_size))
    n = min(n_size for _, n_size in info)
    if info[0][1] != info[1][1]:
        notes.append(f"length mismatch: {TRACE_FILES[0]} {info[0][1]} samples, "
                     f"{TRACE_FILES[1]} {info[1][1]}; using {n}")
    arrays = []
    for name, dt, (header_len, _) in zip(TRACE_FILES, _DTYPES, info):
        if n == 0:
            arrays.append(np.empty(0, dtype=dt))     # mmap cannot map zero bytes
        else:
            arrays.append(np.memmap(res_dir / name, dtype=dt, mode="r",
                                    offset=header_len, shape=(n,)))
    return arrays[0], arrays[1], notes
