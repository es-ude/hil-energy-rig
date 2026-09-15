#!/usr/bin/env python3
"""Sammelt Zeilen von der UART-Bruecke der Debug Probe (DUT GP0/GP1).

Der Parser bleibt bewusst tolerant: unbekannte Zeilen werden geloggt statt
verworfen oder als Fehler behandelt.  Das endgueltige CSV-Format legt erst die
Firmware aus es-ude/OnDeviceTraining#419 fest.
"""
from __future__ import annotations

import argparse
import sys
import time

import serial

from rig import devices, ppk2
from rig.logging_setup import setup
from rig.uart import DEFAULT_BAUD, drain, parse_tolerant


def read_lines(port: str, baud: int, seconds: float, log,
               on_ready=None) -> list[str]:
    """Sammelt Zeilen. `on_ready` wird aufgerufen, nachdem der Puffer leer ist
    -- dort gehoert das Einschalten der Versorgung hin, damit das Boot-Banner
    vollstaendig und ohne Altlast davor ankommt.
    """
    lines: list[str] = []
    # exclusive: waehrend ein Messjob laeuft, wird dieses Werkzeug abgewiesen
    # statt dem Job die Zeilen wegzulesen (rig/uart.py macht dasselbe).
    with serial.Serial(port, baud, timeout=0.2, exclusive=True) as ser:
        dropped = drain(ser)
        if dropped:
            log.info("%d Byte Altlast aus dem Puffer verworfen", dropped)
        if on_ready is not None:
            on_ready()
        t_end = time.monotonic() + seconds
        buf = b""
        while time.monotonic() < t_end:
            chunk = ser.read(4096)
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    lines.append(line)
                    log.info("uart| %s", line)
    return lines




def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default=None, help="Default: Auto per VID/PID")
    ap.add_argument("--probe-serial", default=None,
                    help="Seriennummer der Debug Probe; Pflicht, sobald mehrere am Bus haengen")
    ap.add_argument("--ppk2-serial", default=None,
                    help="Seriennummer des PPK2 fuer --power; Pflicht, sobald mehrere am Bus haengen")
    ap.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--power", action="store_true",
                    help="PPK2 waehrend des Mitschnitts auf 3,3 V schalten. "
                         "Ohne die Option bleibt der Ausgang aus.")
    args = ap.parse_args()

    log, _ = setup("uart_collect")

    port = args.port or devices.find_probe_uart(args.probe_serial)
    log.info("UART: %s @ %d Bd, %.1f s", port, args.baud, args.seconds)

    rig = None
    try:
        on_ready = None
        if args.power:
            rig = ppk2.Ppk2Rig(devices.find_ppk2(args.ppk2_serial),
                               vdd_mv=3300).open()   # startet mit Ausgang aus

            def on_ready():                          # erst leerraeumen, dann an
                log.warning("Schalte 3,3 V EIN")
                rig.power_on()

        lines = read_lines(port, args.baud, args.seconds, log, on_ready)
    finally:
        if rig is not None:
            log.warning("Schalte 3,3 V wieder AUS")
            rig.close()
    parsed, rest = parse_tolerant(lines)

    log.info("Zeilen gesamt: %d, davon strukturiert: %d, unverstanden: %d",
             len(lines), len(parsed), len(rest))
    keys = sorted({p["key"] for p in parsed})
    log.info("Gesehene Keys: %s", keys)
    for r in rest[:10]:
        log.info("unverstanden| %s", r)

    if not lines:
        log.error("Keine UART-Daten. Pruefen: Versorgung an, GP0->Probe RX, "
                  "GP1<-Probe TX, gemeinsame Masse, Baudrate.")
        return 1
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
