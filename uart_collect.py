#!/usr/bin/env python3
"""Collects lines from the Debug Probe's UART bridge (DUT GP0/GP1).

A separate, simple reader (rig-run has its own in rig/uart.py). Parsing
stays deliberately tolerant: unknown lines are logged instead of
discarded. At the end the tool shows the firmware's banner (boot/spec,
INTERFACE.md §3) and every control event `!rig,start` / `!rig,end` -- by
exactly the rule rig-run uses to detect them. Lines that merely contain
the words are ordinary output and are shown as such.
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

UNTERMINATED = " [no line ending]"


def read_lines(port: str, baud: int, seconds: float, log,
               on_ready=None) -> list[str]:
    """Collects lines. `on_ready` is called once the buffer is empty
    -- that is where powering on belongs, so the boot banner arrives
    complete and without stale data in front of it.
    """
    lines: list[str] = []
    # exclusive: while a measurement job runs, this tool is rejected
    # instead of reading the lines away from the job (rig/uart.py does the same).
    with serial.Serial(port, baud, timeout=0.2, exclusive=True) as ser:
        dropped = drain(ser)
        if dropped:
            log.info("%d bytes of stale data discarded from the buffer", dropped)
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
                if not line:                 # records start with \r\n: blank lines
                    continue
                lines.append(line)
                ev = control_event(line)
                log.info("uart| %s%s", line,
                         f"   <- control event '{ev}'" if ev else "")
    # Remainder without a line ending (crash mid-output, wrong baud rate):
    # often the best clue, so show it -- marked, so it never passes as a
    # control event (rig-run does not evaluate it either);
    # at most MAX_LINE_BYTES.
    tail = buf[:MAX_LINE_BYTES].decode("utf-8", errors="replace").strip()
    if tail:
        mark = UNTERMINATED if len(buf) <= MAX_LINE_BYTES else " [no line ending, truncated]"
        lines.append(tail + mark)
        log.info("uart| %s%s", tail, mark)
    return lines


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default=None, help="Default: auto via VID/PID")
    ap.add_argument("--probe-serial", default=None,
                    help="Serial number of the Debug Probe; required as soon as several are on the bus")
    ap.add_argument("--ppk2-serial", default=None,
                    help="Serial number of the PPK2 for --power; required as soon as several are on the bus")
    ap.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--power", action="store_true",
                    help="Switch the PPK2 to 3.3 V during the capture. "
                         "Without the option the output stays off.")
    args = ap.parse_args()

    log, _ = setup("uart_collect")

    port = args.port or devices.find_probe_uart(args.probe_serial)
    log.info("UART: %s @ %d Bd, %.1f s", port, args.baud, args.seconds)

    rig = None
    try:
        on_ready = None
        if args.power:
            rig = ppk2.Ppk2Rig(devices.find_ppk2(args.ppk2_serial),
                               vdd_mv=3300).open()   # starts with the output off

            def on_ready():                          # flush first, then on
                log.warning("Switching 3.3 V ON")
                rig.power_on()

        lines = read_lines(port, args.baud, args.seconds, log, on_ready)
    finally:
        if rig is not None:
            log.warning("Switching 3.3 V OFF again")
            rig.close()

    if not lines:
        log.error("No UART data. Check: power on, GP0->probe RX, "
                  "GP1<-probe TX, common ground, baud rate.")
        return 1

    keys = sorted({clean(l).split(",", 1)[0] for l in lines if "," in clean(l)})
    events = [ev for l in lines if (ev := control_event(l))]
    log.info("Total lines: %d, keys: %s", len(lines), keys)
    log.info("Control events in order: %s", events or "none")
    try:
        spec = parse_banner(lines)
    except ValueError as e:                          # SpecError is a ValueError
        log.warning("No valid banner: %s", e)
    else:
        log.info("Banner: %s, chip=%s, %d kHz, config=%s, driven signals: %s",
                 spec.name, spec.chip, spec.sys_clk_khz, spec.config,
                 ", ".join(signal_name(n) for n in sorted(spec.signals)) or "none")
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
