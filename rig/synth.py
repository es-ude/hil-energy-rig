"""Synthetic traces with exactly known per-phase energy (spec §8.1)."""
from __future__ import annotations

import dataclasses

import numpy as np

SAMPLE_RATE_HZ = 100_000
DT_S = 1.0 / SAMPLE_RATE_HZ
VDD_V = 3.3

PHASE_US = {"forward": 2000, "backward": 2500, "optim": 500}
MARKERS = {"window": 0, "forward": 1, "backward": 2, "optim": 3}
# Selftest signature on D4..D7 (spec §6.1): all four rise together
# SIGNATURE_DELAY_MS after the window, D4..D7 fall after 1/2/3/4 ms.
SIGNATURE_DELAY_MS = 5
SIGNATURE_MS = {4: 1, 5: 2, 6: 3, 7: 4}
NAMES = {**{ch: name for name, ch in MARKERS.items()}, **{ch: f"s{ch}" for ch in SIGNATURE_MS}}


@dataclasses.dataclass(frozen=True)
class Levels:
    idle_uA: float = 20000.0
    forward_uA: float = 26000.0
    backward_uA: float = 25000.0
    optim_uA: float = 24000.0

    def of(self, phase: str) -> float:
        return getattr(self, f"{phase}_uA")


def build_period(steps: int = 10, phase_us: dict[str, int] = PHASE_US,
                 idle_ms: int = 50, markers: dict[str, int] = MARKERS,
                 levels: Levels = Levels(), batch: int = 1,
                 signature: bool = True) -> tuple[np.ndarray, np.ndarray]:
    """One window (D0 high) of `steps` steps + idle. A step is `batch`
    forward/backward pairs followed by one optim phase, the structure of the
    benchmark loop (spec §5.3); batch=1 is the selftest. `signature` puts the
    selftest's D4..D7 pulses into the idle time (current unchanged)."""
    cur, bits = [], []

    def phase(name: str) -> None:
        n = phase_us[name] * SAMPLE_RATE_HZ // 1_000_000
        cur.extend([levels.of(name)] * n)
        bits.extend([(1 << markers["window"]) | (1 << markers[name])] * n)

    for _ in range(steps):
        for _ in range(batch):
            phase("forward")
            phase("backward")
        phase("optim")
    ms = SAMPLE_RATE_HZ // 1000
    n_idle = idle_ms * ms
    idle = [0] * n_idle
    if signature:
        t0 = SIGNATURE_DELAY_MS * ms
        for ch, width in SIGNATURE_MS.items():
            for i in range(t0, t0 + width * ms):
                idle[i] |= 1 << ch
    cur += [levels.idle_uA] * n_idle
    bits += idle
    return np.asarray(cur, dtype=float), np.asarray(bits, dtype=np.uint8)


def expected_phase_uJ(levels: Levels = Levels(),
                      phase_us: dict[str, int] = PHASE_US) -> dict[str, float]:
    return {name: VDD_V * levels.of(name) * 1e-6 * us * 1e-6 * 1e6
            for name, us in phase_us.items()}
