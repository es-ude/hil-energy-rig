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

from rig import devices
from rig.logging_setup import setup

DEFAULT_ADAPTER_KHZ = 5000


def openocd_bin() -> str:
    exe = shutil.which("openocd")
    if not exe:
        sys.exit("openocd nicht im PATH gefunden.")
    return exe


def build_cmd(elf: pathlib.Path, khz: int, verify: bool, reset: bool) -> list[str]:
    program = f"program {elf} " + ("verify " if verify else "") + \
              ("reset " if reset else "") + "exit"
    return [
        openocd_bin(),
        "-f", "interface/cmsis-dap.cfg",
        "-f", "target/rp2350.cfg",
        "-c", f"adapter speed {khz}",
        "-c", program,
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("elf", type=pathlib.Path)
    ap.add_argument("--khz", type=int, default=DEFAULT_ADAPTER_KHZ)
    ap.add_argument("--no-verify", action="store_true")
    ap.add_argument("--no-reset", action="store_true")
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
                    not args.no_verify, not args.no_reset)
    log.info("Kommando: %s", " ".join(cmd))

    proc = subprocess.run(cmd, capture_output=True, text=True)
    for line in (proc.stdout + proc.stderr).splitlines():
        log.info("openocd| %s", line)
    log.info("openocd Exit-Code: %d", proc.returncode)

    if proc.returncode != 0:
        log.error("Flashen fehlgeschlagen. Haengt 3,3 V vom PPK2 am Pico? "
                  "Ohne Versorgung antwortet der RP2350 nicht auf SWD.")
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
