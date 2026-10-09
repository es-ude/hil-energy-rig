"""The selftest firmware's pattern as a synthetic trace (spec §9).

Sample 0 of the span is the sample at which `!rig,start` goes out; the span
ends where `!rig,end` goes out. In between: SYNC_GAP_MS idle, FRAMES frames
of FRAME_MS (all eight signals rise together, signal n falls after n+1 ms,
load current while signal 7 is high), SYNC_GAP_MS idle after the last fall.
"""
from __future__ import annotations

import numpy as np

from .signals import N_SIGNALS, SAMPLE_RATE_HZ, VDD_V

FRAMES = 20
FRAME_MS = 100
SYNC_GAP_MS = 50        # start -> first rise, last fall -> end
BOOT_DELAY_MS = 100     # rig_init banner -> rig_measure_start()
IDLE_UA = 20000.0
LOAD_UA = 26000.0
_MS = SAMPLE_RATE_HZ // 1000


def width_ms(n: int) -> int:
    """High time of signal n in every frame."""
    return n + 1


def span_samples(frames: int = FRAMES) -> int:
    last_fall_ms = SYNC_GAP_MS + (frames - 1) * FRAME_MS + width_ms(N_SIGNALS - 1)
    return (last_fall_ms + SYNC_GAP_MS) * _MS


def frame_rises(frames: int = FRAMES) -> np.ndarray:
    """Sample index (in the span) of every frame's common rise."""
    return (SYNC_GAP_MS + np.arange(frames) * FRAME_MS) * _MS


def build_selftest_span(frames: int = FRAMES, idle_uA: float = IDLE_UA,
                        load_uA: float = LOAD_UA) -> tuple[np.ndarray, np.ndarray]:
    """(current µA float32, bits uint8) from the start line to the end line."""
    if frames < 1:
        raise ValueError(f"frames must be >= 1, got {frames}")
    cur = np.full(span_samples(frames), idle_uA, dtype=np.float32)
    bits = np.zeros(span_samples(frames), dtype=np.uint8)
    for r in frame_rises(frames):
        for n in range(N_SIGNALS):
            bits[r:r + width_ms(n) * _MS] |= np.uint8(1 << n)
        cur[r:r + width_ms(N_SIGNALS - 1) * _MS] = load_uA   # the load ends with signal 7
    return cur, bits


def expected_e_high_uJ(n: int, load_uA: float = LOAD_UA) -> float:
    """Energy of one high interval of signal n (the load runs during all of them)."""
    return VDD_V * load_uA * width_ms(n) * 1e-3


def expected_span_uJ(frames: int = FRAMES, idle_uA: float = IDLE_UA,
                     load_uA: float = LOAD_UA) -> float:
    load_s = frames * width_ms(N_SIGNALS - 1) * 1e-3
    idle_s = span_samples(frames) / SAMPLE_RATE_HZ - load_s
    return VDD_V * (idle_uA * idle_s + load_uA * load_s)
