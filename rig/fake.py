"""FakeBackend: a deterministic rig with no hardware (spec §8.2).

Modes (env RIG_FAKE_MODE) reproduce the failure paths rig-run and rigd must
handle: unhealthy, wrong-chip, no-d0 (missing logic VCC), spec-mismatch
(firmware disagrees with the manifest), config-mismatch (stale .elf: the
firmware echoes another config id), hang (watchdog kill).
"""
from __future__ import annotations

import os
import pathlib
import time

import numpy as np

from .backends import FlashError
from .registry import RigEntry
from .synth import NAMES, PHASE_US, SAMPLE_RATE_HZ, build_period

MODES = ("ok", "unhealthy", "wrong-chip", "no-d0", "spec-mismatch",
         "config-mismatch", "hang", "slow-window", "no-acc")
SLOW_WINDOW_SILENCE_S = 0.5     # slow-window: D0 flat this long after start (#18)


def _mode() -> str:
    m = os.environ.get("RIG_FAKE_MODE", "ok")
    if m not in MODES:
        raise ValueError(f"RIG_FAKE_MODE={m!r}; valid: {MODES}")
    return m


def _log_off(entry: RigEntry) -> None:
    path = os.environ.get("RIG_FAKE_OFF_LOG")
    if path:
        with open(path, "a") as fh:
            fh.write(f"off {entry.rig_id}\n")


class _State:
    """Shared between meter and UART so 'win' lines match sampled windows."""

    def __init__(self, entry: RigEntry):
        self.entry = entry
        self.mode = _mode()
        self.steps = 7 if self.mode == "spec-mismatch" else 10
        self.batch = int(os.environ.get("RIG_FAKE_BATCH", "1"))
        # program() sets it to the manifest's config id; a stale .elf prefixes it
        self.config = "stale_" if self.mode == "config-mismatch" else ""
        self.chip = entry.dut
        self.cur, self.bits = build_period(steps=self.steps, batch=self.batch)
        if self.mode == "no-d0":
            self.bits = np.zeros_like(self.bits)
        # slow-window: this many flat samples before the periodic trace starts
        self.lead = int(SLOW_WINDOW_SILENCE_S * SAMPLE_RATE_HZ) if self.mode == "slow-window" else 0
        self.pos = 0                    # sample position in the periodic trace
        self.period = len(self.cur)
        self.window_len = self.steps * (
            (PHASE_US["forward"] + PHASE_US["backward"]) * self.batch
            + PHASE_US["optim"]) * SAMPLE_RATE_HZ // 1_000_000
        self.programmed = False
        self.uart_start: int | None = None

    def take(self, n: int) -> tuple[np.ndarray, np.ndarray]:
        if self.lead:                   # a long first window: nothing on D0 yet
            k = min(n, self.lead)
            self.lead -= k
            cur, bits = np.zeros(k, dtype=self.cur.dtype), np.zeros(k, dtype=self.bits.dtype)
            if k == n:
                return cur, bits
            c2, b2 = self.take(n - k)
            return np.concatenate([cur, c2]), np.concatenate([bits, b2])
        idx = (np.arange(n) + self.pos) % self.period
        self.pos += n
        return self.cur[idx], self.bits[idx]

    def clk_khz(self) -> int:
        return 150000 if self.chip == "rp2350" else 125000

    def banner(self) -> list[str]:
        clk = self.clk_khz()
        return [
            f"boot,rig_fake,chip={self.chip},work=float32,sys_clk_khz={clk},dwt_cyccnt=yes",
            f"spec,steps_per_window={self.steps},batch={self.batch},config={self.config},"
            f"forward_us=2000,backward_us=2500,optim_us=500,idle_ms=50,"
            "chan=" + "|".join(f"D{ch}:{name}" for ch, name in sorted(NAMES.items())),
        ]

    def wins_between(self, a: int, b: int) -> list[str]:
        """One 'win' line per window that ENDED in sample range [a, b)."""
        us = self.window_len * 1_000_000 // SAMPLE_RATE_HZ
        cpu = self.clk_khz() // 1000            # cycles per us, as banner() reports it
        occ = self.steps * self.batch           # forward/backward per window
        out = []
        first = a // self.period
        for k in range(first, b // self.period + 1):
            end = k * self.period + self.window_len
            if a <= end < b:
                out.append(f"win,{k},{self.steps},{us},{us * cpu},"
                           f"fwd_cyc={PHASE_US['forward'] * cpu * occ},"
                           f"bwd_cyc={PHASE_US['backward'] * cpu * occ},"
                           f"opt_cyc={PHASE_US['optim'] * cpu * self.steps},"
                           f"epoch={k // 8},step={k * self.steps},loss={2.0 / (k + 1):.6g}"
                           + ("" if self.mode == "no-acc" else
                              f",acc={occ * k // (k + 4)}/{occ}"))   # hits over the window's samples, rising
        return out


class FakeMeter:
    def __init__(self, st: _State):
        self.st = st
        self.on = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.on = False
        _log_off(self.st.entry)

    def power_on(self):
        self.on = True

    def power_off(self):
        self.on = False

    def start(self):
        pass

    def stop(self):
        pass

    def collect(self, seconds: float):
        if self.st.mode == "hang":
            while True:
                time.sleep(3600)
        return self.st.take(int(round(seconds * SAMPLE_RATE_HZ)))


class FakeFlasher:
    def __init__(self, st: _State):
        self.st = st

    def detect(self) -> str:
        if self.st.mode == "wrong-chip":
            return "rp2040" if self.st.chip == "rp2350" else "rp2350"
        return self.st.chip

    def program(self, elf: pathlib.Path) -> None:
        if not pathlib.Path(elf).is_file():
            raise FlashError(f"fake: elf not found: {elf}")
        self.st.programmed = True
        try:                                   # echo the submitter's config id like a
            import tomllib                     # real firmware would echo its build config
            m = tomllib.loads((pathlib.Path(elf).parent / "manifest.toml").read_text())
            cid = m["firmware"]["config_id"]
        except (OSError, ValueError, KeyError):
            cid = "unknown"
        # assign, never append: reprogramming must not stack "stale_stale_c"
        self.st.config = ("stale_" if self.st.mode == "config-mismatch" else "") + cid


class FakeUart:
    def __init__(self, st: _State):
        self.st = st

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def drain(self):
        pass

    def read_for(self, seconds: float) -> list[str]:
        self._last = self.st.banner() if self.st.programmed else []
        return self._last

    def stamps(self) -> list[float]:
        return [time.time()] * len(getattr(self, "_last", []))

    def start(self):
        self.st.uart_start = self.st.pos

    def stop(self) -> list[str]:
        if self.st.uart_start is None:
            return []
        lines = self.st.wins_between(self.st.uart_start, self.st.pos)
        self.st.uart_start = None
        self._last = lines
        return lines


class FakeBackend:
    name = "fake"

    def __init__(self):
        self._states: dict[str, _State] = {}

    def _st(self, entry: RigEntry) -> _State:
        if entry.rig_id not in self._states:
            self._states[entry.rig_id] = _State(entry)
        return self._states[entry.rig_id]

    def health(self, entry: RigEntry) -> str | None:
        return "fake: unhealthy (RIG_FAKE_MODE)" if _mode() == "unhealthy" else None

    def force_off(self, entry: RigEntry) -> None:
        _log_off(entry)

    def meter(self, entry: RigEntry) -> FakeMeter:
        return FakeMeter(self._st(entry))

    def flasher(self, entry: RigEntry) -> FakeFlasher:
        return FakeFlasher(self._st(entry))

    def uart(self, entry: RigEntry) -> FakeUart:
        return FakeUart(self._st(entry))
