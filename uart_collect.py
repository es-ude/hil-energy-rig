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

DEFAULT_BAUD = 115200


def drain(ser: serial.Serial, seconds: float = 0.3) -> int:
    """Verwirft alles, was noch im Puffer liegt oder unterwegs ist.

    Nach einem Flash-Vorgang resettet openocd das Target; es bootet und sendet
    sein Banner, das niemand liest. Diese Bytes liegen dann im CDC-Puffer der
    Debug Probe und tauchen beim naechsten Oeffnen als Bruchstueck vor der
    eigentlichen Aufzeichnung auf. reset_input_buffer() allein reicht nicht --
    es leert nur die Host-Seite in diesem Moment, nicht was noch kommt.

    Wird bei stromlosem DUT aufgerufen: alles Ankommende ist dann Altlast.
    """
    dropped = 0
    t_end = time.monotonic() + seconds
    while time.monotonic() < t_end:
        dropped += len(ser.read(4096))
    ser.reset_input_buffer()
    return dropped


def read_lines(port: str, baud: int, seconds: float, log,
               on_ready=None) -> list[str]:
    """Sammelt Zeilen. `on_ready` wird aufgerufen, nachdem der Puffer leer ist
    -- dort gehoert das Einschalten der Versorgung hin, damit das Boot-Banner
    vollstaendig und ohne Altlast davor ankommt.
    """
    lines: list[str] = []
    with serial.Serial(port, baud, timeout=0.2) as ser:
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


def _clean(line: str) -> str:
    """Steuerzeichen entfernen.

    Beim Einschalten des DUT schwingt die UART-Leitung ein und das erste Byte
    kippt -- beobachtet als '\x00boot' statt 'boot'. Das darf den Parser weder
    zum Absturz bringen noch einen Phantom-Key erzeugen.
    """
    return "".join(c for c in line if c.isprintable()).strip()


def parse_tolerant(lines: list[str]) -> tuple[list[dict], list[str]]:
    """Zerlegt 'key,v1,v2,...'-Zeilen. Unpassendes landet in `rest`."""
    parsed: list[dict] = []
    rest: list[str] = []
    for line in lines:
        line = _clean(line)
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2 or not parts[0]:
            rest.append(line)
            continue
        parsed.append({"key": parts[0], "fields": parts[1:], "raw": line})
    return parsed, rest


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default=None, help="Default: Auto per VID/PID")
    ap.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--power", action="store_true",
                    help="PPK2 waehrend des Mitschnitts auf 3,3 V schalten. "
                         "Ohne die Option bleibt der Ausgang aus.")
    args = ap.parse_args()

    log, _ = setup("uart_collect")

    port = args.port or devices.find_probe_uart()
    log.info("UART: %s @ %d Bd, %.1f s", port, args.baud, args.seconds)

    rig = None
    try:
        on_ready = None
        if args.power:
            rig = ppk2.Ppk2Rig(vdd_mv=3300).open()   # startet mit Ausgang aus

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
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        sys.exit(130)
