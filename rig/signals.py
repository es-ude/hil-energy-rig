"""Sample constants and channel/edge/energy helpers shared by the core and
every profile. Nothing here knows what a channel means."""
from __future__ import annotations

import numpy as np

SAMPLE_RATE_HZ = 100_000          # PPK2, fixed
DT_S = 1.0 / SAMPLE_RATE_HZ
VDD_V = 3.3


def channel(bits: np.ndarray, n: int) -> np.ndarray:
    return ((bits >> n) & 1).astype(np.uint8)


def edges(chan: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    d = np.diff(chan.astype(np.int8))
    return np.flatnonzero(d > 0) + 1, np.flatnonzero(d < 0) + 1


def energy_uJ(current_uA: np.ndarray, vdd_v: float = VDD_V, dt_s: float = DT_S) -> float:
    return float(vdd_v * np.sum(current_uA) * 1e-6 * dt_s * 1e6)


def energy_mJ(current_uA: np.ndarray, vdd_v: float = VDD_V, dt_s: float = DT_S) -> float:
    return energy_uJ(current_uA, vdd_v, dt_s) / 1e3


def has_activity(bits: np.ndarray, ch: int) -> bool:
    """Start guard: a channel stuck at 0 OR 1 means no logic-port VCC."""
    rise, fall = edges(channel(bits, ch))
    return len(rise) + len(fall) > 0


def high_intervals(chan: np.ndarray, offset: int = 0) -> list[tuple[int, int]]:
    """(start, end) of complete high phases; clipped ones are dropped."""
    rise, fall = edges(chan)
    # First fall after each rise; linear, the core runs this on all eight
    # channels of every repeat (a fast channel has 10^5+ pulses).
    idx = np.searchsorted(fall, rise, side="right")
    ok = idx < len(fall)
    return [(offset + int(r), offset + int(f)) for r, f in zip(rise[ok], fall[idx[ok]])]
