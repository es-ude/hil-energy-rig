"""Profile train_steps: energy per training step inside D0 windows
(INTERFACE-419.md §5). Everything that knows window/forward/backward/optim."""
from __future__ import annotations

import logging
import pathlib
import statistics

from ...capture import Capture
from ...manifest import Manifest
from ...uart import FirmwareSpec, SpecError
from .. import ProfileError
from . import analysis, energy
from .check import check_job, read_uart_csv
from .records import WINDOW, TrainSpec, parse_wins, phase_cycles

NAME = "train_steps"


def _ts(spec: FirmwareSpec) -> TrainSpec:
    try:
        return TrainSpec.of(spec)
    except SpecError as e:
        raise ProfileError(str(e)) from None


def validate(spec: FirmwareSpec, manifest: Manifest) -> None:
    ts = _ts(spec)
    if manifest.n_steps is None:
        raise ProfileError("profile train_steps needs [measurement] n_steps")
    if ts.steps_per_window != manifest.n_steps:
        raise ProfileError(f"firmware steps_per_window={ts.steps_per_window} but "
                           f"manifest n_steps={manifest.n_steps}: wrong or stale .elf?")
    if ts.batch < 1:              # divisor of the per-phase occurrence counts
        raise ProfileError(f"firmware reports batch={ts.batch}, must be >= 1")


def trigger(spec: FirmwareSpec) -> int | None:
    return spec.channel_of(WINDOW)


def analyze(cap: Capture, meta: dict, log: logging.Logger) -> list[str]:
    ts = _ts(cap.spec)
    results = []
    losses_first: list[float] = []
    losses_last: list[float] = []
    accs_first: list[float] = []
    accs_last: list[float] = []
    for rep in cap.repeats():
        wins = parse_wins(rep.uart_lines)
        uart_us = statistics.median(w.us for w in wins) if wins else None
        # No cycle counter (RP2040): the firmware sends zeros, which are not
        # measurements. Leave cyc empty instead of failing rigctl check.
        cyc = (phase_cycles(wins, ts.steps_per_window, ts.batch, ts.markers)
               if cap.spec.dwt_cyccnt else {})
        r = analysis.analyze_repeat(rep.current_uA, rep.bits, ts.markers,
                                    ts.steps_per_window, rep.index, uart_us, cyc)
        results.append(r)
        log.info("repeat %d: %d windows, E_step=%.3f uJ, I=%.1f uA, uart dt %+.3f %%",
                 r.repeat, r.windows, r.e_step_uJ, r.i_mean_uA, r.uart_dt_pct)
        with_loss = [w.loss for w in wins if w.loss is not None]
        if with_loss:
            losses_first.append(with_loss[0])
            losses_last.append(with_loss[-1])
        with_acc = [w.acc for w in wins if w.acc is not None]
        if with_acc:
            accs_first.append(with_acc[0])
            accs_last.append(with_acc[-1])
    energy.write_energy_csv(cap.res_dir / "energy.csv", results)
    meta.update(steps_per_window=ts.steps_per_window, batch=ts.batch,
                markers={k: f"D{v}" for k, v in ts.markers.items()})
    if losses_first:
        meta["loss_first"], meta["loss_last"] = losses_first, losses_last
    if accs_first:                          # information only; rigctl check does not judge it
        meta["acc_first"], meta["acc_last"] = accs_first, accs_last
    agg = analysis.aggregate(results)
    log.info("aggregate: E_step=%.3f uJ over %d repeats", agg.e_step_uJ, len(results))
    return energy.uart_warnings(results)


def check(res_dir: pathlib.Path, meta: dict) -> list[str]:
    rows = energy.read_energy_csv(res_dir / "energy.csv")
    wins = read_uart_csv(res_dir / "uart.csv") if (res_dir / "uart.csv").exists() else {}
    return check_job(rows, meta, wins)
