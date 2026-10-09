#!/usr/bin/env python3
"""Langzeitstabilitaet: driftet die Messung ueber eine lange Kampagne?

Haelt das DUT durchgehend versorgt und misst in festen Abstaenden ein kurzes
Fenster: Mittelstrom, Energie des Fensters und, fuer die mit --signals
gewaehlten Signale, die mediane Energie je High-Puls. Eine Drift --
Erwaermung von Chip, Flash oder PPK2-Shunt -- wuerde in einer Kampagne mit
vielen Messpunkten hintereinander wie ein Effekt aussehen, obwohl sie nur die
Reihenfolge der Messungen abbildet.

Laeuft ohne Bundle gegen die Firmware, die gerade auf dem DUT ist (vorher mit
flash.py flashen). Ergebnis als CSV in logs/, plus eine lineare Regression am
Ende. CSV-Spalten tragen keine Leerzeichen: `signal_<n>_...` steht fuer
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
    """'0,3,7' -> [0, 3, 7]; 'all' -> alle acht; 'none' oder '' -> []."""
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
                f"{item!r}: Signalnummer 0..{N_SIGNALS - 1}, 'all' oder 'none' erwartet")
        out.add(int(item))
    return sorted(out)


def columns(signals: list[int]) -> list[str]:
    cols = ["t_s", "samples", "i_mean_uA", "e_window_mJ"]
    for n in signals:
        cols += [f"signal_{n}_pulses", f"signal_{n}_e_high_uJ"]
    return cols


def window_row(t_s: float, cur: np.ndarray, bits: np.ndarray,
               signals: list[int]) -> dict:
    """Kennzahlen einer Stichprobe. Nur vollstaendige High-Pulse zaehlen;
    am Fensterrand angeschnittene fallen weg (wie in channels.csv)."""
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
    """Ein frisches Fenster. Ppk2Rig puffert alles, was der PPK2 liefert, bis
    stop() es verwirft; liefe das Sampling durch die Pause weiter, laese
    collect() die Daten der Pause statt des Fensters."""
    rig.start()
    try:
        return rig.collect(seconds)
    finally:
        rig.stop()


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Langzeitstabilitaet von Strom und Energie bei durchgehend "
                    "versorgtem DUT (Firmware vorher mit flash.py flashen).")
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--every", type=float, default=15.0,
                    help="Abstand zwischen den Stichproben in Sekunden")
    ap.add_argument("--window", type=float, default=2.0,
                    help="Laenge einer Stichprobe in Sekunden")
    ap.add_argument("--signals", type=parse_signals, default="all",
                    help="Signale, deren mediane Energie je High-Puls mitgeschrieben "
                         "wird: '0,3,7', 'all' (Default) oder 'none'")
    ap.add_argument("--yes-power-on", action="store_true", required=True,
                    help="Bestaetigt, dass der PPK2 das DUT fuer die ganze Dauer "
                         "mit 3,3 V versorgen darf")
    ap.add_argument("--ppk2-serial", default=None,
                    help="Seriennummer des PPK2; Pflicht, sobald mehrere am Bus haengen")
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
        log.warning("Schalte 3,3 V EIN fuer %.0f Minuten", args.minutes)
        rig.power_on()
        # Erstes Fenster verwerfen: es enthaelt noch den Bootvorgang des DUT
        # und liefert dadurch weniger Pulse und einen zu niedrigen
        # Mittelstrom. Ohne dieses Verwerfen taeuscht die Regression eine
        # Drift von +2 % vor, die in Wirklichkeit eine einzige Stichprobe ist.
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
                     "  ".join(f"{signal_name(s)}: {row[f'signal_{s}_pulses']} Pulse"
                               for s in args.signals))
            time.sleep(max(0.0, args.every - args.window))

        log.warning("Schalte 3,3 V wieder AUS")
        rig.power_off()

    # --- Auswertung -----------------------------------------------------
    if not rows:
        log.error("Keine Stichprobe genommen (--minutes zu kurz?)")
        return 1
    t = np.array([r["t_s"] for r in rows])
    log.info("=== Drift ueber %.1f Minuten, %d Stichproben ===",
             (t[-1] - t[0]) / 60, len(rows))
    series = [("i_mean_uA", "uA", "Mittelstrom"), ("e_window_mJ", "mJ", "Fensterenergie")]
    series += [(f"signal_{s}_e_high_uJ", "uJ", f"{signal_name(s)} E/Puls")
               for s in args.signals]
    for key, unit, label in series:
        v = np.array([r[key] for r in rows], dtype=float)
        ok = np.isfinite(v)
        if ok.sum() < 3:
            continue
        slope, icept = np.polyfit(t[ok], v[ok], 1)
        span = slope * (t[ok][-1] - t[ok][0])
        log.info("%-18s start %.4f %s  ende %.4f %s", label, v[ok][0], unit,
                 v[ok][-1], unit)
        log.info("                   Steigung %+.4f %s/min -> %+.4f %s ueber den Lauf "
                 "(%+.3f %% vom Mittel)",
                 slope * 60, unit, span, unit, 100 * span / v[ok].mean())
        log.info("                   Streuung um die Gerade: %.3f %% ",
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
