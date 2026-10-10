"""Sample constants and signal/edge/energy helpers. Eight equal signals,
named `signal 0` ... `signal 7`; nothing here knows what a signal means."""
from __future__ import annotations

import numpy as np

SAMPLE_RATE_HZ = 100_000          # PPK2, fixed
DT_S = 1.0 / SAMPLE_RATE_HZ
VDD_V = 3.3
N_SIGNALS = 8                     # PPK2 logic port D0..D7 = bit n of the bits byte


def signal_name(n: int) -> str:
    """The visible name of signal n (CSV, meta, CLI output)."""
    if not 0 <= n < N_SIGNALS:
        raise ValueError(f"signal index {n} outside 0..{N_SIGNALS - 1}")
    return f"signal {n}"


def channel(bits: np.ndarray, n: int) -> np.ndarray:
    return ((bits >> n) & 1).astype(np.uint8)


def edges(chan: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    d = np.diff(chan.astype(np.int8))
    return np.flatnonzero(d > 0) + 1, np.flatnonzero(d < 0) + 1


def energy_uJ(current_uA: np.ndarray, vdd_v: float = VDD_V, dt_s: float = DT_S) -> float:
    return float(vdd_v * np.sum(current_uA) * 1e-6 * dt_s * 1e6)


def energy_mJ(current_uA: np.ndarray, vdd_v: float = VDD_V, dt_s: float = DT_S) -> float:
    return energy_uJ(current_uA, vdd_v, dt_s) / 1e3


def high_intervals(chan: np.ndarray, offset: int = 0) -> list[tuple[int, int]]:
    """(start, end) of complete high phases; clipped ones are dropped."""
    rise, fall = edges(chan)
    # First fall after each rise; linear (a fast signal has 10^5+ pulses).
    idx = np.searchsorted(fall, rise, side="right")
    ok = idx < len(fall)
    return [(offset + int(r), offset + int(f)) for r, f in zip(rise[ok], fall[idx[ok]])]
