#!/usr/bin/env python3
"""Flasht eine .elf per openocd ueber die Debug Probe (CMSIS-DAP / SWD).

Die USB-Buchse des Pico bleibt leer -- Flash, Reset und Logs laufen
ausschliesslich ueber die Probe.  Der Pico muss dafuer vom PPK2 versorgt sein.

Am Rig haengen mehrere Probes am selben Bus, deshalb wird openocd immer auf
eine Seriennummer festgenagelt (--probe-serial); die eigentliche Arbeit macht
`rig.flash`, dieses Skript ist nur die Hand-Bedienung dafuer.
"""
from __future__ import annotations

import argparse
import pathlib
import sys
import time

import serial

from rig import devices, ppk2
from rig.backends import FlashError
from rig.flash import DEFAULT_ADAPTER_KHZ, detect_chip, program
from rig.logging_setup import setup

DEFAULT_TARGET = "auto"


def resolve_probe_serial(given: str | None, log) -> str | None:
    """--probe-serial, oder die einzige Probe am Bus. None = mehrdeutig/keine."""
    if given:
        return given
    serials = sorted({p.serial_number for p in devices._probe_ports(None)
                      if p.serial_number})
    if len(serials) == 1:
        log.info("Genau eine Debug Probe am Bus: %s", serials[0])
        return serials[0]
    if not serials:
        log.error("Keine Debug Probe am USB gefunden. Sichtbare Ports:\n  %s",
                  "\n  ".join(str(p) for p in devices.list_ports()))
        return None
    log.error("Mehrere Debug Probes am Bus (%s) -- bitte --probe-serial "
              "angeben.", ", ".join(serials))
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("elf", type=pathlib.Path)
    ap.add_argument("--probe-serial", default=None,
                    help="Seriennummer der Debug Probe. Weglassen ist nur "
                         "erlaubt, wenn genau eine Probe am Bus haengt.")
    ap.add_argument("--khz", type=int, default=DEFAULT_ADAPTER_KHZ)
    ap.add_argument("--target", default=DEFAULT_TARGET,
                    help="openocd-Targetscript ohne .cfg, oder 'auto' fuer "
                         f"Chip-Erkennung (Default: {DEFAULT_TARGET})")
    ap.add_argument("--no-verify", action="store_true",
                    help="Flash nach dem Schreiben nicht zuruecklesen")
    ap.add_argument("--no-reset", action="store_true",
                    help="DUT nach dem Flashen angehalten lassen, z. B. um "
                         "einen Debugger anzuhaengen")
    ap.add_argument("--settle", type=float, default=1.0,
                    help="Wartezeit nach dem Einschalten, bevor openocd "
                         "verbindet (Default 1.0 s). Zu kurz -> 'Failed to "
                         "connect multidrop'.")
    ap.add_argument("--retries", type=int, default=2,
                    help="Wiederholungen bei fehlgeschlagener SWD-Verbindung")
    ap.add_argument("--power", action="store_true",
                    help="PPK2 waehrend des Flashens auf 3,3 V schalten. Ohne "
                         "diese Option bleibt der Ausgang aus -- dann muss das "
                         "DUT anderweitig versorgt sein, sonst antwortet es "
                         "nicht auf SWD.")
    ap.add_argument("--ppk2-serial", default=None,
                    help="Seriennummer des PPK2 fuer --power; Pflicht, sobald "
                         "mehrere am Bus haengen")
    args = ap.parse_args()

    log, _ = setup("flash")

    if not args.elf.is_file():
        log.error("Datei nicht gefunden: %s", args.elf)
        return 2

    warn = devices.warn_if_pico_usb_connected()
    if warn:
        log.error(warn)
        return 2

    serial = resolve_probe_serial(args.probe_serial, log)
    if serial is None:
        return 2

    try:
        log.info("Debug Probe (UART-Bruecke) auf %s",
                 devices.find_probe_uart(serial))
    except devices.DeviceNotFound as e:
        log.warning("Probe-CDC-Port nicht gefunden: %s", e)

    rig = None
    try:
        if args.power:
            rig = ppk2.Ppk2Rig(devices.find_ppk2(args.ppk2_serial),
                               vdd_mv=3300).open()   # startet mit Ausgang aus
            log.warning("Schalte 3,3 V EIN fuer die Dauer des Flashens")
            rig.power_on()
            time.sleep(args.settle)                  # Anlaufzeit des DUT
        else:
            log.info("PPK2-Ausgang bleibt aus (--power nicht gesetzt)")

        target = (detect_chip(serial, args.khz, log)
                  if args.target == "auto" else args.target)
        program(args.elf.resolve(), serial, target, args.khz, args.retries, log,
                verify=not args.no_verify, reset=not args.no_reset)
    except FlashError as e:
        log.error("%s", e)
        return 1
    finally:
        if rig is not None:
            log.warning("Schalte 3,3 V wieder AUS")
            rig.close()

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
