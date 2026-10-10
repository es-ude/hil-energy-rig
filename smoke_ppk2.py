#!/usr/bin/env python3
"""Stufe 6a/6b des Smoke-Tests.

Ohne Argumente (6a): Ausgang bleibt AUS, es wird nur geprueft, dass der PPK2
ansprechbar ist und ohne Last samplet.

Mit --power-on (6b, NUR nach ausdruecklicher Freigabe): 3,3 V an, Stromaufnahme
des DUT messen und plausibilisieren.

Mit --logic (6e): zusaetzlich die Signale signal 0..7 (PPK2-Logic D0..D7)
auswerten.
"""
from __future__ import annotations

import argparse
import sys

import numpy as np
import serial

from rig import devices, ppk2
from rig.logging_setup import setup
from rig.signals import N_SIGNALS, SAMPLE_RATE_HZ, channel, edges, energy_uJ, signal_name


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--power-on", action="store_true",
                    help="3,3 V einschalten (nur nach Freigabe!)")
    ap.add_argument("--seconds", type=float, default=2.0)
    ap.add_argument("--logic", action="store_true",
                    help="Signale signal 0..7 (PPK2-Logic D0..D7) auswerten (Gate 6e)")
    ap.add_argument("--ppk2-serial", default=None,
                    help="Seriennummer des PPK2; Pflicht, sobald mehrere am Bus haengen")
    args = ap.parse_args()

    log, _ = setup("smoke_ppk2")

    warn = devices.warn_if_pico_usb_connected()
    if warn:
        log.error(warn)
        return 2

    log.info("Sichtbare CDC-ACM-Ports:")
    for p in devices.list_ports():
        log.info("  %s", p)

    port = devices.find_ppk2(args.ppk2_serial)
    log.info("PPK2 auf %s", port)

    with ppk2.Ppk2Rig(port, vdd_mv=3300) as rig:
        log.info("Source-Meter-Modus, Vdd=3300 mV gesetzt, Ausgang=%s",
                 "AN" if rig.output_on else "AUS")
        assert not rig.output_on, "Regel 1 verletzt: Ausgang war beim Start an"

        if args.power_on:
            log.warning("Schalte 3,3 V EIN")
            rig.power_on()
        else:
            log.info("Ausgang bleibt AUS (Stufe 6a)")

        rig.start()
        try:
            cur, bits = rig.collect(args.seconds)
        finally:
            rig.stop()

        n = len(cur)
        expect = int(args.seconds * SAMPLE_RATE_HZ)
        log.info("Samples: %d in %.2f s (erwartet ~%d, Ausbeute %.1f %%)",
                 n, args.seconds, expect, 100.0 * n / max(expect, 1))
        if n == 0:
            log.error("Keine Samples erhalten -- Sampling laeuft nicht.")
            return 1

        log.info("Strom: mean=%.2f uA  median=%.2f uA  min=%.2f uA  max=%.2f uA",
                 float(np.mean(cur)), float(np.median(cur)),
                 float(np.min(cur)), float(np.max(cur)))
        log.info("Energie ueber das Fenster: %.4f mJ", energy_uJ(cur) / 1e3)

        if args.logic:
            log.info("--- Gate 6e: Signale ---")
            log.info("digital-bits Samples: %d, distinkte Werte: %s",
                     len(bits), sorted(set(bits.tolist()))[:16])
            for s in range(N_SIGNALS):
                c = channel(bits, s)
                rise, fall = edges(c)
                if len(rise) or len(fall):
                    log.info("  %s (D%d): high-Anteil %.1f %%, %d steigende / "
                             "%d fallende Flanken -> ~%.2f Hz",
                             signal_name(s), s, 100.0 * float(np.mean(c)),
                             len(rise), len(fall), len(rise) / args.seconds)
                else:
                    log.info("  %s (D%d): konstant %d (keine Flanken)",
                             signal_name(s), s, int(c[0]) if len(c) else -1)

        if rig.output_on:
            log.warning("Schalte 3,3 V wieder AUS")
            rig.power_off()

    log.info("Fertig. Ausgang ist aus.")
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
