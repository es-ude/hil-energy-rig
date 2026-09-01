#!/usr/bin/env python3
"""Flasht eine .elf per openocd ueber die Debug Probe (CMSIS-DAP / SWD).

Die USB-Buchse des Pico bleibt leer -- Flash, Reset und Logs laufen
ausschliesslich ueber die Probe.  Der Pico muss dafuer vom PPK2 versorgt sein.
"""
from __future__ import annotations

import argparse
import pathlib
import shutil
import subprocess
import sys
import time

from rig import devices, ppk2
from rig.logging_setup import setup

DEFAULT_ADAPTER_KHZ = 5000
# DUT ist derzeit ein Pico 1. Fuer ein Pico 2 --target rp2350 uebergeben.
DEFAULT_TARGET = "rp2040"


def openocd_bin() -> str:
    exe = shutil.which("openocd")
    if not exe:
        sys.exit("openocd nicht im PATH gefunden.")
    return exe


def build_cmd(elf: pathlib.Path, khz: int, verify: bool, reset: bool,
              target: str = DEFAULT_TARGET) -> list[str]:
    program = f"program {elf} " + ("verify " if verify else "") + \
              ("reset " if reset else "") + "exit"
    return [
        openocd_bin(),
        "-f", "interface/cmsis-dap.cfg",
        "-f", f"target/{target}.cfg",
        "-c", f"adapter speed {khz}",
        "-c", program,
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("elf", type=pathlib.Path)
    ap.add_argument("--khz", type=int, default=DEFAULT_ADAPTER_KHZ)
    ap.add_argument("--target", default=DEFAULT_TARGET,
                    help=f"openocd-Targetscript ohne .cfg (Default: {DEFAULT_TARGET})")
    ap.add_argument("--no-verify", action="store_true")
    ap.add_argument("--no-reset", action="store_true")
    ap.add_argument("--power", action="store_true",
                    help="PPK2 waehrend des Flashens auf 3,3 V schalten. Ohne "
                         "diese Option bleibt der Ausgang aus -- dann muss das "
                         "DUT anderweitig versorgt sein, sonst antwortet es "
                         "nicht auf SWD.")
    args = ap.parse_args()

    log, _ = setup("flash")

    if not args.elf.is_file():
        log.error("Datei nicht gefunden: %s", args.elf)
        return 2

    warn = devices.warn_if_pico_usb_connected()
    if warn:
        log.error(warn)
        return 2

    try:
        log.info("Debug Probe (UART-Bruecke) auf %s", devices.find_probe_uart())
    except devices.DeviceNotFound as e:
        log.warning("Probe-CDC-Port nicht gefunden: %s", e)

    cmd = build_cmd(args.elf.resolve(), args.khz,
                    not args.no_verify, not args.no_reset, args.target)
    log.info("Kommando: %s", " ".join(cmd))

    rig = None
    try:
        if args.power:
            rig = ppk2.Ppk2Rig(vdd_mv=3300).open()   # startet mit Ausgang aus
            log.warning("Schalte 3,3 V EIN fuer die Dauer des Flashens")
            rig.power_on()
            time.sleep(0.3)                          # Anlaufzeit des DUT
        else:
            log.info("PPK2-Ausgang bleibt aus (--power nicht gesetzt)")

        proc = subprocess.run(cmd, capture_output=True, text=True)
    finally:
        if rig is not None:
            log.warning("Schalte 3,3 V wieder AUS")
            rig.close()

    for line in (proc.stdout + proc.stderr).splitlines():
        log.info("openocd| %s", line)
    log.info("openocd Exit-Code: %d", proc.returncode)

    if proc.returncode != 0:
        log.error("Flashen fehlgeschlagen. Versorgt der PPK2 das DUT "
                  "(--power)? Und passt --target=%s zum verbauten Chip?",
                  args.target)
    return proc.returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except devices.DeviceNotFound as e:
        print(f"\nGeraet nicht gefunden:\n{e}\n", file=sys.stderr)
        sys.exit(3)
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        sys.exit(130)
