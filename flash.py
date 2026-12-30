#!/usr/bin/env python3
"""Flashes an .elf with openocd via the Debug Probe (CMSIS-DAP / SWD).

The Pico's USB socket stays empty -- flash, reset and logs go exclusively
through the probe.  For that the Pico must be powered by the PPK2.

The rig has several probes on the same bus, so openocd is always pinned to
one serial number (--probe-serial); the actual work is done by `rig.flash`,
this script is only the manual front end for it.

An ST-Link needs `--target stm32f4x|stm32f7x --interface interface/stlink.cfg
--probe-serial <iSerial>`: the default `--target auto` tries only the RP chips,
and the probe auto-pick finds only Debug Probes.
"""
from __future__ import annotations

import argparse
import pathlib
import sys
import time

import serial

from rig import devices, ppk2
from rig.backends import FlashError
from rig.elf import ElfError, require_arch
from rig.flash import RP_CANDIDATES, detect_chip, program
from rig.logging_setup import setup
from rig.targets import DEFAULT_INTERFACE, TARGETS, resolve_target

DEFAULT_TARGET = "auto"


def resolve_probe_serial(given: str | None, log) -> str | None:
    """--probe-serial, or the only probe on the bus. None = ambiguous/none."""
    if given:
        return given
    serials = sorted({p.serial_number for p in devices._probe_ports(None)
                      if p.serial_number})
    if len(serials) == 1:
        log.info("Exactly one Debug Probe on the bus: %s", serials[0])
        return serials[0]
    if not serials:
        log.error("No Debug Probe found on USB. Visible ports:\n  %s",
                  "\n  ".join(str(p) for p in devices.list_ports()))
        return None
    log.error("Several Debug Probes on the bus (%s) -- please specify "
              "--probe-serial.", ", ".join(serials))
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("elf", type=pathlib.Path)
    ap.add_argument("--probe-serial", default=None,
                    help="Serial number of the Debug Probe. May only be omitted "
                         "if exactly one probe is on the bus.")
    ap.add_argument("--interface", default=DEFAULT_INTERFACE,
                    help="openocd interface script of the probe "
                         f"(default: {DEFAULT_INTERFACE})")
    ap.add_argument("--khz", type=int, default=None,
                    help="default: the target's speed (RP 5000 kHz, STM32: the cfg's)")
    ap.add_argument("--target", default=DEFAULT_TARGET,
                    help="auto, a known dut (rp2040, rp2350, stm32f4x, stm32f7x), or any "
                         "openocd target script name without .cfg")
    ap.add_argument("--no-verify", action="store_true",
                    help="Do not read the flash back after writing")
    ap.add_argument("--no-reset", action="store_true",
                    help="Leave the DUT halted after flashing, e.g. to "
                         "attach a debugger")
    ap.add_argument("--settle", type=float, default=1.0,
                    help="Wait after power-on before openocd connects "
                         "(default 1.0 s). Too short -> 'Failed to "
                         "connect multidrop'.")
    ap.add_argument("--retries", type=int, default=2,
                    help="Retries on a failed SWD connection")
    ap.add_argument("--power", action="store_true",
                    help="Switch the PPK2 to 3.3 V while flashing. Without "
                         "this option the output stays off -- then the DUT "
                         "must be powered some other way, otherwise it does "
                         "not answer on SWD.")
    ap.add_argument("--ppk2-serial", default=None,
                    help="Serial number of the PPK2 for --power; required as soon "
                         "as several are on the bus")
    args = ap.parse_args()

    log, _ = setup("flash")

    if not args.elf.is_file():
        log.error("File not found: %s", args.elf)
        return 2

    warn = devices.warn_if_pico_usb_connected()
    if warn:
        log.error(warn)
        return 2

    serial = resolve_probe_serial(args.probe_serial, log)
    if serial is None:
        return 2

    try:
        log.info("Debug Probe (UART bridge) on %s",
                 devices.find_probe_uart(serial))
    except devices.DeviceNotFound as e:
        log.warning("Probe CDC port not found: %s", e)

    rig = None
    try:
        if args.power:
            rig = ppk2.Ppk2Rig(devices.find_ppk2(args.ppk2_serial),
                               vdd_mv=3300).open()   # starts with the output off
            log.warning("Switching 3.3 V ON for the duration of flashing")
            rig.power_on()
            time.sleep(args.settle)                  # DUT start-up time
        else:
            log.info("PPK2 output stays off (--power not set)")

        if args.target == "auto":
            target = TARGETS[detect_chip(serial, RP_CANDIDATES, log, args.interface,
                                         args.khz)]
        else:
            target = resolve_target(args.target)
        if target.dut in TARGETS:
            try:
                require_arch(args.elf, target)
            except (ElfError, OSError) as e:
                log.error("%s", e)
                return 2
        else:
            log.info("unknown target %s: plain recipe, ELF architecture not checked",
                     target.dut)
        unconfirmed = program(args.elf.resolve(), serial, target, args.retries, log,
                              interface=args.interface, khz=args.khz,
                              verify=not args.no_verify, reset=not args.no_reset)
        if unconfirmed is not None:
            log.warning("final reset not confirmed: %s. The image is flashed and verified; "
                        "if the UART shows no banner, power-cycle the DUT.",
                        unconfirmed or "openocd gave no reason")
    except FlashError as e:
        log.error("%s", e)
        return 1
    finally:
        if rig is not None:
            log.warning("Switching 3.3 V OFF again")
            rig.close()

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except devices.DeviceNotFound as e:
        print(f"\nDevice not found:\n{e}\n", file=sys.stderr)
        sys.exit(3)
    except serial.SerialException as e:
        # exclusive=True on both sides: while rigd runs a job on this rig, the
        # ports are locked and pyserial reports 'Could not exclusively lock port'.
        print(f"\nPort busy or gone (is a measurement job running? rigctl list):\n{e}\n",
              file=sys.stderr)
        sys.exit(4)
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        sys.exit(130)
