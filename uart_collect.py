#!/usr/bin/env python3
"""Sammelt Zeilen von der UART-Bruecke der Debug Probe (DUT GP0/GP1).

Eigener, einfacher Leser (rig-run hat seinen eigenen in rig/uart.py). Die
Auswertung bleibt bewusst tolerant: unbekannte Zeilen werden geloggt statt
verworfen. Am Ende zeigt das Werkzeug das Banner der Firmware (boot/spec,
INTERFACE.md §3) und jedes Steuerereignis `!rig,start` / `!rig,end` -- nach
genau der Regel, nach der rig-run sie erkennt. Zeilen, die die Woerter nur
enthalten, sind gewoehnliche Ausgabe und werden als solche gezeigt.
"""
from __future__ import annotations

import argparse
import sys
import time

import serial

from rig import devices, ppk2
from rig.logging_setup import setup
from rig.signals import signal_name
from rig.uart import DEFAULT_BAUD, MAX_LINE_BYTES, clean, control_event, drain, parse_banner

UNTERMINATED = " [ohne Zeilenende]"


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
                if not line:                 # Records beginnen mit \r\n: Leerzeilen
                    continue
                lines.append(line)
                ev = control_event(line)
                log.info("uart| %s%s", line,
                         f"   <- Steuerereignis '{ev}'" if ev else "")
    # Rest ohne Zeilenende (Absturz mitten in der Ausgabe, falsche Baudrate):
    # oft der beste Hinweis, also zeigen -- markiert, damit er nie als
    # Steuerereignis durchgeht (rig-run wertet ihn ebenso wenig aus);
    # hoechstens MAX_LINE_BYTES.
    tail = buf[:MAX_LINE_BYTES].decode("utf-8", errors="replace").strip()
    if tail:
        mark = UNTERMINATED if len(buf) <= MAX_LINE_BYTES else " [ohne Zeilenende, gekuerzt]"
        lines.append(tail + mark)
        log.info("uart| %s%s", tail, mark)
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

    if not lines:
        log.error("Keine UART-Daten. Pruefen: Versorgung an, GP0->Probe RX, "
                  "GP1<-Probe TX, gemeinsame Masse, Baudrate.")
        return 1

    keys = sorted({clean(l).split(",", 1)[0] for l in lines if "," in clean(l)})
    events = [ev for l in lines if (ev := control_event(l))]
    log.info("Zeilen gesamt: %d, Keys: %s", len(lines), keys)
    log.info("Steuerereignisse in Reihenfolge: %s", events or "keine")
    try:
        spec = parse_banner(lines)
    except ValueError as e:                          # SpecError ist ein ValueError
        log.warning("Kein gueltiges Banner: %s", e)
    else:
        log.info("Banner: %s, chip=%s, %d kHz, config=%s, getriebene Signale: %s",
                 spec.name, spec.chip, spec.sys_clk_khz, spec.config,
                 ", ".join(signal_name(n) for n in sorted(spec.signals)) or "keine")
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
