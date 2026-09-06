"""openocd over the Debug Probe, pinned to one probe by `adapter serial`."""
from __future__ import annotations

import logging
import pathlib
import shutil
import subprocess
import time

from .backends import FlashError

DEFAULT_ADAPTER_KHZ = 5000
TARGETS = ("rp2350", "rp2040")      # detection order
_log = logging.getLogger(__name__)


def openocd_bin() -> str:
    exe = shutil.which("openocd")
    if not exe:
        raise FlashError("openocd not in PATH")
    return exe


def openocd_cmd(probe_serial: str, target: str, khz: int, commands: list[str]) -> list[str]:
    cmd = [openocd_bin(), "-f", "interface/cmsis-dap.cfg",
           "-c", f"adapter serial {probe_serial}",
           "-f", f"target/{target}.cfg",
           "-c", f"adapter speed {khz}"]
    for c in commands:
        cmd += ["-c", c]
    return cmd


def _run(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode, proc.stdout + proc.stderr


def detect_chip(probe_serial: str, khz: int = DEFAULT_ADAPTER_KHZ, log=None) -> str:
    """Which target script talks to the chip behind this probe.

    RP2350 answers SWD DPv3, RP2040 DPv2 multidrop; the wrong script fails with
    'Failed to connect multidrop', which does not look like 'wrong chip'."""
    log = log or _log
    out = ""
    for tgt in TARGETS:
        rc, out = _run(openocd_cmd(probe_serial, tgt, khz, ["init; shutdown"]))
        if rc == 0:
            core = next((l.split("]", 1)[-1].strip() for l in out.splitlines()
                         if "processor detected" in l), "?")
            log.info("chip detected: %s (%s)", tgt, core)
            return tgt
        log.info("  %s does not answer", tgt)
    raise FlashError(f"no known chip behind probe {probe_serial}: is the DUT "
                     f"powered and SWD connected?\n{out}")


def program(elf: pathlib.Path, probe_serial: str, target: str,
            khz: int = DEFAULT_ADAPTER_KHZ, retries: int = 2, log=None,
            verify: bool = True, reset: bool = True) -> None:
    """verify/reset off is for the hand tool (flash.py) only, e.g. to attach a
    debugger to the freshly flashed, still halted chip. rig-run keeps both."""
    log = log or _log
    tcl = (f"program {{{elf}}} " + ("verify " if verify else "")     # Tcl braces:
           + ("reset " if reset else "") + "exit")                    # no substitution
    cmd = openocd_cmd(probe_serial, target, khz, [tcl])
    out = ""
    for attempt in range(retries + 1):
        rc, out = _run(cmd)
        if rc == 0:
            log.info("flashed %s via probe %s (%s)", elf.name, probe_serial, target)
            return
        log.warning("openocd failed (attempt %d/%d)", attempt + 1, retries + 1)
        if attempt < retries:
            time.sleep(0.5)
    raise FlashError(f"flashing {elf.name} failed after {retries + 1} attempts:\n{out}")


class OpenocdFlasher:
    def __init__(self, probe_serial: str, target: str,
                 khz: int = DEFAULT_ADAPTER_KHZ, log=None):
        self.probe_serial, self.target, self.khz, self.log = probe_serial, target, khz, log

    def detect(self) -> str:
        return detect_chip(self.probe_serial, self.khz, self.log)

    def program(self, elf: pathlib.Path) -> None:
        program(elf, self.probe_serial, self.target, self.khz, log=self.log)
