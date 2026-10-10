"""openocd over the Debug Probe, pinned to one probe by `adapter serial`.

Every openocd call runs under a time budget (spec §5.1): Popen, waited on in
POLL_S steps that call the caller's pump (rig-run keeps polling meter and
UART and notices a cancel), killed when the budget runs out or the pump
raises. Retries share the step's budget. The hand tool flash.py calls the
same functions without a pump and with the default budget."""
from __future__ import annotations

import logging
import pathlib
import shutil
import subprocess
import time
from collections.abc import Callable

from .backends import FlashError

DEFAULT_ADAPTER_KHZ = 5000
TARGETS = ("rp2350", "rp2040")      # detection order
OPENOCD_MAX_S = 60                  # one detect or flash step, all attempts (spec §5.1)
POLL_S = 0.02                       # same cadence as rig-run's pump (run.POLL_S)
RETRY_PAUSE_S = 0.5                 # between flash attempts, inside the budget
_log = logging.getLogger(__name__)

Pump = Callable[[], None]


class FlashTimeout(FlashError):
    """openocd ran out of its budget and was killed. step/attempt/attempts
    let rig-run say what timeout_s was spent on."""

    def __init__(self, step: str, attempt: int, attempts: int, budget_s: float):
        super().__init__(f"openocd {step} ran out of its {max(budget_s, 0.0):.1f} s budget "
                         f"(attempt {attempt}/{attempts}); killed")
        self.step, self.attempt, self.attempts, self.budget_s = step, attempt, attempts, budget_s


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


def _run(cmd: list[str], budget_s: float, pump: Pump | None,
         step: str, attempt: int, attempts: int) -> tuple[int, str]:
    """openocd under a budget. pump() runs every POLL_S while it works; when
    the budget runs out or pump raises (cancel, stall, invalid banner),
    openocd is killed and reaped before the exception leaves."""
    if budget_s <= 0:
        raise FlashTimeout(step, attempt, attempts, budget_s)
    deadline = time.monotonic() + budget_s
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        while True:
            try:
                out, _ = proc.communicate(timeout=POLL_S)
                return proc.returncode, out or ""
            except subprocess.TimeoutExpired:
                pass                    # communicate() keeps what it read so far
            if time.monotonic() >= deadline:
                raise FlashTimeout(step, attempt, attempts, budget_s)
            if pump is not None:
                pump()
    except BaseException:
        proc.kill()
        proc.communicate()              # reap: no zombie, pipes closed
        raise


def _pause(seconds: float, pump: Pump | None) -> None:
    """Sleep that keeps pumping (rig-run's meter must not starve)."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        if pump is not None:
            pump()
        time.sleep(min(POLL_S, left))


def detect_chip(probe_serial: str, khz: int = DEFAULT_ADAPTER_KHZ, log=None,
                budget_s: float = OPENOCD_MAX_S, pump: Pump | None = None) -> str:
    """Which target script talks to the chip behind this probe.

    RP2350 answers SWD DPv3, RP2040 DPv2 multidrop; the wrong script fails with
    'Failed to connect multidrop', which does not look like 'wrong chip'.
    All targets share one budget.

    `reset halt` (spec §4.3): the old image stays halted from detection until
    program, so it cannot print a fresh-looking banner after t_flash. Residual
    risk: whether the halt persists after openocd's shutdown is a hardware
    check (spec §12). If it does not, an old image that reboots by itself
    between t_flash and program's own halt could still emit a banner that
    looks fresh."""
    log = log or _log
    deadline = time.monotonic() + budget_s
    out = ""
    for i, tgt in enumerate(TARGETS, 1):
        rc, out = _run(openocd_cmd(probe_serial, tgt, khz, ["init; reset halt; shutdown"]),
                       deadline - time.monotonic(), pump, "detect", i, len(TARGETS))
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
            verify: bool = True, reset: bool = True,
            budget_s: float = OPENOCD_MAX_S, pump: Pump | None = None) -> None:
    """verify/reset off is for the hand tool (flash.py) only, e.g. to attach a
    debugger to the freshly flashed, still halted chip. rig-run keeps both.
    All attempts and the pauses between them share budget_s."""
    log = log or _log
    tcl = (f"program {{{elf}}} " + ("verify " if verify else "")     # Tcl braces:
           + ("reset " if reset else "") + "exit")                    # no substitution
    cmd = openocd_cmd(probe_serial, target, khz, [tcl])
    deadline = time.monotonic() + budget_s
    attempts = retries + 1
    out = ""
    for attempt in range(1, attempts + 1):
        rc, out = _run(cmd, deadline - time.monotonic(), pump, "flash", attempt, attempts)
        if rc == 0:
            log.info("flashed %s via probe %s (%s)", elf.name, probe_serial, target)
            return
        log.warning("openocd failed (attempt %d/%d)", attempt, attempts)
        if attempt < attempts:
            _pause(min(RETRY_PAUSE_S, max(0.0, deadline - time.monotonic())), pump)
    raise FlashError(f"flashing {elf.name} failed after {attempts} attempts:\n{out}")


class OpenocdFlasher:
    def __init__(self, probe_serial: str, target: str,
                 khz: int = DEFAULT_ADAPTER_KHZ, log=None):
        self.probe_serial, self.target, self.khz, self.log = probe_serial, target, khz, log

    def detect(self, budget_s: float = OPENOCD_MAX_S, pump: Pump | None = None) -> str:
        return detect_chip(self.probe_serial, self.khz, self.log, budget_s=budget_s, pump=pump)

    def program(self, elf: pathlib.Path, budget_s: float = OPENOCD_MAX_S,
                pump: Pump | None = None) -> None:
        program(elf, self.probe_serial, self.target, self.khz, log=self.log,
                budget_s=budget_s, pump=pump)
