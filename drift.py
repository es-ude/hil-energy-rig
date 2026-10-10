#!/usr/bin/env python3
"""Long-term stability: does the measurement drift over a long campaign?

Keeps the DUT powered continuously and measures a short window at fixed
intervals: mean current, energy of the window and, for the signals chosen
with --signals, the median energy per high pulse. A drift -- heating of the
chip, flash or PPK2 shunt -- would look like an effect in a campaign with
many measurement points in a row, although it only reflects the order of
the measurements.

Runs without a bundle against the firmware currently on the DUT (flash it
first with flash.py). Result as CSV in logs/, plus a linear regression at
the end. CSV columns contain no spaces: `signal_<n>_...` stands for
`signal n`.
"""
from __future__ import annotations

import argparse
import csv
import statistics
import sys
import time

import numpy as np
import serial

from rig import devices, ppk2
from rig.logging_setup import LOG_DIR, setup, stamp
from rig.signals import N_SIGNALS, channel, energy_uJ, high_intervals, signal_name


def parse_signals(text: str) -> list[int]:
    """'0,3,7' -> [0, 3, 7]; 'all' -> all eight; 'none' or '' -> []."""
    text = text.strip().lower()
    if text in ("", "none"):
        return []
    if text == "all":
        return list(range(N_SIGNALS))
    out: set[int] = set()
    for item in text.split(","):
        item = item.strip()
        if not item.isdigit() or int(item) >= N_SIGNALS:
            raise argparse.ArgumentTypeError(
                f"{item!r}: expected signal number 0..{N_SIGNALS - 1}, 'all' or 'none'")
        out.add(int(item))
    return sorted(out)


def columns(signals: list[int]) -> list[str]:
    cols = ["t_s", "samples", "i_mean_uA", "e_window_mJ"]
    for n in signals:
        cols += [f"signal_{n}_pulses", f"signal_{n}_e_high_uJ"]
    return cols


def window_row(t_s: float, cur: np.ndarray, bits: np.ndarray,
               signals: list[int]) -> dict:
    """Metrics of one sample window. Only complete high pulses count; those
    cut off at the window edge are dropped (as in channels.csv)."""
    n = len(cur)
    row: dict = {
        "t_s": round(t_s, 1), "samples": n,
        "i_mean_uA": round(float(np.mean(cur)), 2) if n else float("nan"),
        "e_window_mJ": round(energy_uJ(cur) / 1e3, 6) if n else float("nan"),
    }
    for s in signals:
        iv = high_intervals(channel(bits, s))
        row[f"signal_{s}_pulses"] = len(iv)
        row[f"signal_{s}_e_high_uJ"] = (
            round(statistics.median([energy_uJ(cur[a:b]) for a, b in iv]), 4)
            if iv else float("nan"))
    return row


def sample(rig: ppk2.Ppk2Rig, seconds: float) -> tuple[np.ndarray, np.ndarray]:
    """A fresh window. Ppk2Rig buffers everything the PPK2 delivers until
    stop() discards it; if sampling kept running through the pause,
    collect() would read the pause's data instead of the window's."""
    rig.start()
    try:
        return rig.collect(seconds)
    finally:
        rig.stop()


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Long-term stability of current and energy with a continuously "
                    "powered DUT (flash the firmware first with flash.py).")
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--every", type=float, default=15.0,
                    help="Interval between sample windows in seconds")
    ap.add_argument("--window", type=float, default=2.0,
                    help="Length of one sample window in seconds")
    ap.add_argument("--signals", type=parse_signals, default="all",
                    help="Signals whose median energy per high pulse is recorded: "
                         "'0,3,7', 'all' (default) or 'none'")
    ap.add_argument("--yes-power-on", action="store_true", required=True,
                    help="Confirms that the PPK2 may power the DUT with 3.3 V "
                         "for the whole duration")
    ap.add_argument("--ppk2-serial", default=None,
                    help="Serial number of the PPK2; required as soon as several are on the bus")
    args = ap.parse_args()

    log, _ = setup("drift")
    warn = devices.warn_if_pico_usb_connected()
    if warn:
        log.error(warn)
        return 2

    out = LOG_DIR / f"{stamp()}_drift.csv"
    rows: list[dict] = []
    port = devices.find_ppk2(args.ppk2_serial)
    with ppk2.Ppk2Rig(port, vdd_mv=3300) as rig, out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=columns(args.signals))
        w.writeheader()
        log.warning("Switching 3.3 V ON for %.0f minutes", args.minutes)
        rig.power_on()
        # Discard the first window: it still contains the DUT's boot and
        # therefore yields fewer pulses and too low a mean current. Without
        # this discard the regression fakes a drift of +2 % that is in
        # reality a single sample window.
        sample(rig, args.window)
        t0 = time.monotonic()
        t_end = t0 + args.minutes * 60

        while time.monotonic() < t_end:
            cur, bits = sample(rig, args.window)
            row = window_row(time.monotonic() - t0, cur, bits, args.signals)
            rows.append(row)
            w.writerow(row)
            fh.flush()
            log.info("t=%6.1f s  I=%8.1f uA  E=%9.4f mJ  %s", row["t_s"],
                     row["i_mean_uA"], row["e_window_mJ"],
                     "  ".join(f"{signal_name(s)}: {row[f'signal_{s}_pulses']} pulses"
                               for s in args.signals))
            time.sleep(max(0.0, args.every - args.window))

        log.warning("Switching 3.3 V OFF again")
        rig.power_off()

    # --- evaluation -----------------------------------------------------
    if not rows:
        log.error("No sample window taken (--minutes too short?)")
        return 1
    t = np.array([r["t_s"] for r in rows])
    log.info("=== Drift over %.1f minutes, %d sample windows ===",
             (t[-1] - t[0]) / 60, len(rows))
    series = [("i_mean_uA", "uA", "mean current"), ("e_window_mJ", "mJ", "window energy")]
    series += [(f"signal_{s}_e_high_uJ", "uJ", f"{signal_name(s)} E/pulse")
               for s in args.signals]
    for key, unit, label in series:
        v = np.array([r[key] for r in rows], dtype=float)
        ok = np.isfinite(v)
        if ok.sum() < 3:
            continue
        slope, icept = np.polyfit(t[ok], v[ok], 1)
        span = slope * (t[ok][-1] - t[ok][0])
        log.info("%-18s start %.4f %s  end %.4f %s", label, v[ok][0], unit,
                 v[ok][-1], unit)
        log.info("                   slope %+.4f %s/min -> %+.4f %s over the run "
                 "(%+.3f %% of the mean)",
                 slope * 60, unit, span, unit, 100 * span / v[ok].mean())
        log.info("                   scatter around the line: %.3f %% ",
                 100 * np.std(v[ok] - (slope * t[ok] + icept)) / v[ok].mean())
    log.info("CSV: %s", out)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except devices.DeviceNotFound as e:
        print(f"\nDevice not found:\n{e}\n", file=sys.stderr)
        sys.exit(3)
    except serial.SerialException as e:
        # exclusive=True on both sides: while rigd runs a job on this rig, the
        # ports are locked and pyserial reports 'Could not exclusively lock port'.
        print(f"\nPort busy or gone (is a measurement job running? rigctl list):\n{e}\n",
              file=sys.stderr)
        sys.exit(4)
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        sys.exit(130)
