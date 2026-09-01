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
# Kandidaten fuer die automatische Chip-Erkennung, in dieser Reihenfolge.
TARGETS = ("rp2350", "rp2040")
DEFAULT_TARGET = "auto"


def openocd_bin() -> str:
    exe = shutil.which("openocd")
    if not exe:
        sys.exit("openocd nicht im PATH gefunden.")
    return exe


def detect_target(khz: int, log) -> str:
    """Ermittelt, welches openocd-Targetscript zum verbauten Chip passt.

    Ein RP2350 antwortet mit SWD DPv3, ein RP2040 mit DPv2 im Multidrop --
    das falsche Script scheitert mit "Failed to connect multidrop", was nicht
    nach "falscher Chip" aussieht. Boards werden an diesem Rig getauscht,
    deshalb wird geprueft statt angenommen. Das DUT muss dafuer versorgt sein.
    """
    for tgt in TARGETS:
        proc = subprocess.run(
            [openocd_bin(), "-f", "interface/cmsis-dap.cfg",
             "-f", f"target/{tgt}.cfg", "-c", f"adapter speed {khz}",
             "-c", "init; shutdown"],
            capture_output=True, text=True)
        if proc.returncode == 0:
            core = "unbekannt"
            for line in (proc.stdout + proc.stderr).splitlines():
                if "processor detected" in line:
                    core = line.split("]", 1)[-1].strip()
                    break
            log.info("Chip erkannt: %s (%s)", tgt, core)
            return tgt
        log.info("  %s passt nicht", tgt)
    raise RuntimeError(
        "Kein passendes Targetscript gefunden. Ist das DUT versorgt "
        "(--power) und die SWD-Verbindung gesteckt?")


def build_cmd(elf: pathlib.Path, khz: int, verify: bool, reset: bool,
              target: str) -> list[str]:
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
                    help="openocd-Targetscript ohne .cfg, oder 'auto' fuer "
                         f"Chip-Erkennung (Default: {DEFAULT_TARGET})")
    ap.add_argument("--no-verify", action="store_true")
    ap.add_argument("--no-reset", action="store_true")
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

    rig = None
    try:
        if args.power:
            rig = ppk2.Ppk2Rig(vdd_mv=3300).open()   # startet mit Ausgang aus
            log.warning("Schalte 3,3 V EIN fuer die Dauer des Flashens")
            rig.power_on()
            time.sleep(args.settle)                  # Anlaufzeit des DUT
        else:
            log.info("PPK2-Ausgang bleibt aus (--power nicht gesetzt)")

        target = (detect_target(args.khz, log)
                  if args.target == "auto" else args.target)
        cmd = build_cmd(args.elf.resolve(), args.khz,
                        not args.no_verify, not args.no_reset, target)
        log.info("Kommando: %s", " ".join(cmd))

        for attempt in range(args.retries + 1):
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode == 0:
                break
            if attempt < args.retries:
                log.warning("SWD-Verbindung fehlgeschlagen (Versuch %d/%d), "
                            "neuer Anlauf", attempt + 1, args.retries + 1)
                time.sleep(0.5)
    finally:
        if rig is not None:
            log.warning("Schalte 3,3 V wieder AUS")
            rig.close()

    for line in (proc.stdout + proc.stderr).splitlines():
        log.info("openocd| %s", line)
    log.info("openocd Exit-Code: %d", proc.returncode)

    if proc.returncode != 0:
        log.error("Flashen fehlgeschlagen. Versorgt der PPK2 das DUT "
                  "(--power)? Passt der ELF zum erkannten Chip (%s)?", target)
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
