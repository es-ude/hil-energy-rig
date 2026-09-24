#!/usr/bin/env python3
"""Langzeitstabilitaet: driftet die Messung ueber eine lange Kampagne?

Haelt das DUT durchgehend versorgt und misst in festen Abstaenden ein kurzes
Fenster. Eine Drift -- Erwaermung von Chip, Flash oder PPK2-Shunt -- wuerde in
einer Kampagne mit vielen Messpunkten hintereinander wie ein Effekt aussehen,
obwohl sie nur die Reihenfolge der Messungen abbildet.

Ergebnis als CSV in logs/, plus eine lineare Regression am Ende.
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
from rig.profiles.train_steps import analysis
from rig.logging_setup import LOG_DIR, setup, stamp

# Kanalbelegung der Selbsttest-Firmware (siehe README, Abschnitt Phasen-Split).
# Ein Messjob nimmt seine Marker aus dem Manifest; drift.py laeuft ohne Bundle
# gegen genau diese Firmware und traegt sie deshalb selbst.
MARKER_WINDOW_CH = 0                                        # D0 <- GP2
MARKER_PHASE_CHS = {"forward": 1, "backward": 2, "optimizer": 3}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--every", type=float, default=15.0,
                    help="Abstand zwischen den Stichproben in Sekunden")
    ap.add_argument("--window", type=float, default=2.0,
                    help="Laenge einer Stichprobe in Sekunden")
    ap.add_argument("--yes-power-on", action="store_true", required=True)
    ap.add_argument("--ppk2-serial", default=None,
                    help="Seriennummer des PPK2; Pflicht, sobald mehrere am Bus haengen")
    args = ap.parse_args()

    log, _ = setup("drift")
    warn = devices.warn_if_pico_usb_connected()
    if warn:
        log.error(warn)
        return 2

    out = LOG_DIR / f"{stamp()}_drift.csv"
    cols = ["t_s", "i_mean_uA", "e_window_mJ", "e_step_uJ", "windows", "samples"]
    for ph in MARKER_PHASE_CHS:
        cols.append(f"{ph}_e_uJ")

    rows = []
    port = devices.find_ppk2(args.ppk2_serial)
    with ppk2.Ppk2Rig(port, vdd_mv=3300) as rig, out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        log.warning("Schalte 3,3 V EIN fuer %.0f Minuten", args.minutes)
        rig.power_on()
        rig.start()
        # Erstes Fenster verwerfen: es enthaelt noch den Bootvorgang des DUT
        # und liefert dadurch weniger Marker-Fenster und einen zu niedrigen
        # Mittelstrom. Ohne dieses Verwerfen taeuscht die Regression eine
        # Drift von +2 % vor, die in Wirklichkeit eine einzige Stichprobe ist.
        rig.collect(args.window)
        t0 = time.monotonic()
        t_end = t0 + args.minutes * 60

        while time.monotonic() < t_end:
            cur, bits = rig.collect(args.window)
            t = time.monotonic() - t0
            wins = analysis.find_windows(bits, MARKER_WINDOW_CH)
            row = {"t_s": round(t, 1),
                   "i_mean_uA": round(float(cur.mean()), 2) if len(cur) else float("nan"),
                   "windows": len(wins), "samples": len(cur)}
            if wins:
                e = [analysis.energy_mJ(cur[a:b]) for a, b in wins]
                row["e_window_mJ"] = round(statistics.median(e), 6)
                row["e_step_uJ"] = round(statistics.median(e) / 10 * 1e3, 4)
                for ph, ch in MARKER_PHASE_CHS.items():
                    good = []
                    for a, b in wins:
                        iv = analysis.phase_intervals(bits, ch, a, b)
                        if iv:
                            good.append(statistics.median(
                                [analysis.energy_mJ(cur[lo:hi]) for lo, hi in iv]))
                    row[f"{ph}_e_uJ"] = (round(statistics.median(good) * 1e3, 4)
                                         if good else float("nan"))
            else:
                for k in ("e_window_mJ", "e_step_uJ"):
                    row[k] = float("nan")
                for ph in MARKER_PHASE_CHS:
                    row[f"{ph}_e_uJ"] = float("nan")
            rows.append(row)
            w.writerow(row)
            fh.flush()
            log.info("t=%6.1f s  I=%8.1f uA  E_step=%8.4f uJ  Fenster=%d",
                     t, row["i_mean_uA"], row["e_step_uJ"], row["windows"])
            time.sleep(max(0.0, args.every - args.window))

        rig.stop()
        log.warning("Schalte 3,3 V wieder AUS")
        rig.power_off()

    # --- Auswertung -----------------------------------------------------
    t = np.array([r["t_s"] for r in rows])
    log.info("=== Drift ueber %.1f Minuten, %d Stichproben ===",
             (t[-1] - t[0]) / 60, len(rows))
    for key, unit in (("i_mean_uA", "uA"), ("e_step_uJ", "uJ")):
        v = np.array([r[key] for r in rows], dtype=float)
        ok = np.isfinite(v)
        if ok.sum() < 3:
            continue
        slope, icept = np.polyfit(t[ok], v[ok], 1)
        span = slope * (t[ok][-1] - t[ok][0])
        log.info("%-12s start %.2f %s  ende %.2f %s", key, v[ok][0], unit,
                 v[ok][-1], unit)
        log.info("             Steigung %+.4f %s/min -> %+.3f %s ueber den Lauf "
                 "(%+.3f %% vom Mittel)",
                 slope * 60, unit, span, unit, 100 * span / v[ok].mean())
        log.info("             Streuung um die Gerade: %.3f %% ",
                 100 * np.std(v[ok] - (slope * t[ok] + icept)) / v[ok].mean())
    log.info("CSV: %s", out)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except devices.DeviceNotFound as e:
        print(f"\nGeraet nicht gefunden:\n{e}\n", file=sys.stderr)
        sys.exit(3)
    except serial.SerialException as e:
        # exclusive=True on both sides: while rigd runs a job on this rig, the
        # ports are locked and pyserial reports 'Could not exclusively lock port'.
        print(f"\nPort belegt oder weg (laeuft gerade ein Messjob? rigctl list):\n{e}\n",
              file=sys.stderr)
        sys.exit(4)
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        sys.exit(130)
