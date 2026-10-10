#!/usr/bin/env python3
"""Stage 6a/6b of the smoke test.

Without arguments (6a): the output stays OFF; it only checks that the PPK2
responds and samples without a load.

With --power-on (6b, ONLY after explicit go-ahead): 3.3 V on, measure the
DUT's current draw and sanity-check it.

With --logic (6e): additionally evaluate the signals signal 0..7 (PPK2
logic D0..D7).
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
                    help="Switch on 3.3 V (only after go-ahead!)")
    ap.add_argument("--seconds", type=float, default=2.0)
    ap.add_argument("--logic", action="store_true",
                    help="Evaluate signals signal 0..7 (PPK2 logic D0..D7) (gate 6e)")
    ap.add_argument("--ppk2-serial", default=None,
                    help="Serial number of the PPK2; required as soon as several are on the bus")
    args = ap.parse_args()

    log, _ = setup("smoke_ppk2")

    warn = devices.warn_if_pico_usb_connected()
    if warn:
        log.error(warn)
        return 2

    log.info("Visible CDC-ACM ports:")
    for p in devices.list_ports():
        log.info("  %s", p)

    port = devices.find_ppk2(args.ppk2_serial)
    log.info("PPK2 on %s", port)

    with ppk2.Ppk2Rig(port, vdd_mv=3300) as rig:
        log.info("Source meter mode, Vdd=3300 mV set, output=%s",
                 "ON" if rig.output_on else "OFF")
        assert not rig.output_on, "rule 1 violated: output was on at start"

        if args.power_on:
            log.warning("Switching 3.3 V ON")
            rig.power_on()
        else:
            log.info("Output stays OFF (stage 6a)")

        rig.start()
        try:
            cur, bits = rig.collect(args.seconds)
        finally:
            rig.stop()

        n = len(cur)
        expect = int(args.seconds * SAMPLE_RATE_HZ)
        log.info("Samples: %d in %.2f s (expected ~%d, yield %.1f %%)",
                 n, args.seconds, expect, 100.0 * n / max(expect, 1))
        if n == 0:
            log.error("No samples received -- sampling is not running.")
            return 1

        log.info("Current: mean=%.2f uA  median=%.2f uA  min=%.2f uA  max=%.2f uA",
                 float(np.mean(cur)), float(np.median(cur)),
                 float(np.min(cur)), float(np.max(cur)))
        log.info("Energy over the window: %.4f mJ", energy_uJ(cur) / 1e3)

        if args.logic:
            log.info("--- gate 6e: signals ---")
            log.info("digital-bits samples: %d, distinct values: %s",
                     len(bits), sorted(set(bits.tolist()))[:16])
            for s in range(N_SIGNALS):
                c = channel(bits, s)
                rise, fall = edges(c)
                if len(rise) or len(fall):
                    log.info("  %s (D%d): high share %.1f %%, %d rising / "
                             "%d falling edges -> ~%.2f Hz",
                             signal_name(s), s, 100.0 * float(np.mean(c)),
                             len(rise), len(fall), len(rise) / args.seconds)
                else:
                    log.info("  %s (D%d): constant %d (no edges)",
                             signal_name(s), s, int(c[0]) if len(c) else -1)

        if rig.output_on:
            log.warning("Switching 3.3 V OFF again")
            rig.power_off()

    log.info("Done. Output is off.")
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
