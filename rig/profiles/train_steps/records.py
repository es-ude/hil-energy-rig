"""train_steps records: the win line and what the spec line says about the
training loop (INTERFACE-419.md §3)."""
from __future__ import annotations

import dataclasses
import math

from ...uart import FirmwareSpec, SpecError, _kv, parse_tolerant

WINDOW = "window"
ROLES = (WINDOW, "forward", "backward", "optim")
PHASE_CYC_KEYS = {"forward": "fwd_cyc", "backward": "bwd_cyc", "optim": "opt_cyc"}


@dataclasses.dataclass(frozen=True)
class TrainSpec:
    steps_per_window: int
    batch: int
    markers: dict[str, int]
    phase_us: dict[str, int]
    idle_ms: int

    @classmethod
    def of(cls, spec: FirmwareSpec) -> "TrainSpec":
        # Only the profile's own roles; any other named channel belongs to the
        # core (channels.csv) and is not a training phase.
        markers = {name: n for n, name in spec.channels.items() if name in ROLES}
        if WINDOW not in markers:
            raise SpecError(f"train_steps needs a '{WINDOW}' channel, firmware names "
                            f"{sorted(markers) or 'none'}")
        f = spec.fields
        try:
            return cls(steps_per_window=int(f["steps_per_window"]),
                       batch=int(f.get("batch", 1)), markers=markers,
                       phase_us={k[:-3]: int(v) for k, v in f.items() if k.endswith("_us")},
                       idle_ms=int(f.get("idle_ms", 0)))
        except KeyError as e:
            raise SpecError(f"train_steps needs {e.args[0]} in the spec line") from None
        except ValueError as e:
            raise SpecError(f"malformed spec field: {e}") from None

    def window_ms(self) -> float:
        return self.steps_per_window * sum(self.phase_us.values()) / 1000.0 + self.idle_ms


def expected_occurrences(name: str, steps: int, batch: int) -> int:
    """How often a marker goes high per window: forward/backward once per
    sample (steps*batch), optim once per step, the window itself once."""
    if name == WINDOW:
        return 1
    if name in ("forward", "backward"):
        return steps * batch
    return steps


@dataclasses.dataclass(frozen=True)
class WinLine:
    nr: int
    steps: int
    us: int
    cyc: int
    extra: dict[str, str] = dataclasses.field(default_factory=dict)

    @property
    def loss(self) -> float | None:
        """None when absent, unparsable or NaN (the selftest sends loss=nan:
        it has no loss, and 'nan < nan' must not read as 'did not decrease')."""
        try:
            v = float(self.extra["loss"])
        except (KeyError, ValueError):
            return None
        return None if math.isnan(v) else v

    @property
    def acc(self) -> float | None:
        """Window accuracy in [0, 1] from acc=<hits>/<n> (INTERFACE-419.md §3).
        Only that form: a bare number is what a truncated field looks like.
        None when absent, malformed, n == 0 or out of range; never raises."""
        hits, sep, n = self.extra.get("acc", "").partition("/")
        if not sep:
            return None
        try:
            v = int(hits) / int(n)
        except (ValueError, ArithmeticError):      # garbage, n == 0, int too big for a float
            return None
        return v if 0.0 <= v <= 1.0 else None

    def cycles(self, key: str) -> int | None:
        try:
            return int(self.extra[key])
        except (KeyError, ValueError):
            return None


def parse_wins(lines: list[str]) -> list[WinLine]:
    out = []
    for p in parse_tolerant(lines)[0]:
        if p["key"] != "win" or len(p["fields"]) < 4:
            continue
        try:
            nr, steps, us, cyc = (int(f) for f in p["fields"][:4])
        except ValueError:
            continue
        out.append(WinLine(nr, steps, us, cyc, _kv(p["fields"][4:])))
    return out


def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    n = len(xs)
    return (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2) if xs else float("nan")


def phase_cycles(wins: list[WinLine], steps: int, batch: int,
                 markers: dict[str, int]) -> dict[str, float]:
    """Median DWT cycles per OCCURRENCE of each marker, from the win lines:
    per-window sums divided by expected_occurrences(). Only names the
    firmware actually reported (window: always, from the positional field)."""
    out: dict[str, float] = {}
    if not wins:
        return out
    out[WINDOW] = _median([float(w.cyc) for w in wins])
    for name in markers:
        key = PHASE_CYC_KEYS.get(name)
        if key is None:
            continue
        vals = [w.cycles(key) for w in wins]
        vals = [float(v) for v in vals if v is not None]
        if vals:
            out[name] = _median(vals) / expected_occurrences(name, steps, batch)
    return out
