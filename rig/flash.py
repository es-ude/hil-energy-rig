"""openocd through the rig's debug probe, pinned to one probe by `adapter serial`.

The probe's interface cfg comes from the registry: the Debug Probe's
cmsis-dap by default, an ST-Link for STM32 boards. The per-target recipe
lives here: the extra -c around the target cfg (from rig.targets), the
command sequence of each recipe, and how detection tells the chip from
openocd's output. "plain" is the RP2040 form, used by the STM32s and any
unknown target name too. "rp2350" serves both architectures of the same die
with one config (it needs Raspberry Pi's openocd fork) and adds the two
guards that fork lacks: it selects the active core and proves the halt.

Every openocd call runs under a time budget (spec §5.1): Popen, waited on in
POLL_S steps that call the caller's pump (rig-run keeps polling meter and
UART and notices a cancel), killed when the budget runs out or the pump
raises. Retries share the step's budget. The hand tool flash.py calls the
same functions without a pump and with the default budget."""
from __future__ import annotations

import dataclasses
import logging
import pathlib
import re
import shutil
import subprocess
import time
from collections.abc import Callable

from .backends import FlashError
from .registry import RigEntry
from .targets import DEFAULT_INTERFACE, DETECT_ORDER, TARGETS, Target, core_owner

OPENOCD_MAX_S = 60                  # one detect or flash step, all attempts (spec §5.1)
POLL_S = 0.02                       # same cadence as rig-run's pump (run.POLL_S)
RETRY_PAUSE_S = 0.5                 # between flash attempts, inside the budget
_log = logging.getLogger(__name__)

Pump = Callable[[], None]

# The rp2350 cfg ends with `targets rp2350.cm0`; while RISC-V is active, program
# would find no flash bank there and verify would fail.
RP2350_SELECT = "if {[rp2350.rv0 was_examined]} {targets rp2350.rv0}"
# `reset halt` silently skips cores that are not there, so rc 0 alone proves no
# halt. The marker lets detect_chip say which core failed instead of falling
# through to rp2040.
RP2350_HALT_GUARD = ("if {[[target current] curstate] ne {halted}} "
                     '{echo "rig-not-halted [target current]"; shutdown error}')
RP2350_ACTIVE_ECHO = 'echo "rig-active-core [target current]"'
RP2350_FINAL_RESET = 'if {[catch {reset run} e]} {echo "rig-reset-unconfirmed $e"}'
RP_CANDIDATES = tuple(TARGETS[d] for d in DETECT_ORDER)

# Line start only: openocd quotes the failing Tcl source, marker included, in its errors.
_NOT_HALTED = re.compile(r"^rig-not-halted (\S+)", re.MULTILINE)
_ACTIVE_CORE = re.compile(r"^rig-active-core (\S+)", re.MULTILINE)
# A literal space: \s would run on into the next line when the error text is empty.
_RESET_UNCONFIRMED = re.compile(r"^rig-reset-unconfirmed (.*)", re.MULTILINE)
# The name only, never rNpM; the M7 erratum warnings around it do not match.
_CORE_LINE = re.compile(r"\] (\S+) r\d+p\d+ processor detected")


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


def openocd_cmd(probe_serial: str, target: Target, commands: list[str],
                interface: str = DEFAULT_INTERFACE, khz: int | None = None) -> list[str]:
    """khz overrides the target's adapter speed. A target without one (the
    STM32 cfgs manage their own) gets no `adapter speed` unless khz is given."""
    cmd = [openocd_bin(), "-f", interface, "-c", f"adapter serial {probe_serial}"]
    for c in target.before:
        cmd += ["-c", c]
    cmd += ["-f", target.cfg]
    if speed := khz or target.khz:
        cmd += ["-c", f"adapter speed {speed}"]
    for c in (*target.after, *commands):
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


def config_check(cmd: list[str], budget_s: float = 10.0) -> tuple[int, str]:
    """One run of a config-only argv (OpenocdFlasher.config_check_cmds). It
    runs outside a job: one attempt, no pump."""
    return _run(cmd, budget_s, None, "config check", 1, 1)


def _detect_commands(target: Target) -> list[str]:
    if target.recipe == "rp2350":
        return ["init", RP2350_SELECT, "reset halt", RP2350_HALT_GUARD,
                RP2350_ACTIVE_ECHO, "shutdown"]
    return ["init; reset halt; shutdown"]


def detect_cmds(probe_serial: str, candidates: tuple[Target, ...],
                interface: str = DEFAULT_INTERFACE, khz: int | None = None) -> list[list[str]]:
    """One argv per candidate, in order: exactly what detect_chip runs."""
    return [openocd_cmd(probe_serial, t, _detect_commands(t), interface, khz)
            for t in candidates]


def program_cmd(elf: pathlib.Path, probe_serial: str, target: Target,
                interface: str = DEFAULT_INTERFACE, khz: int | None = None,
                verify: bool = True, reset: bool = True) -> list[str]:
    """Exactly what program runs. Tcl braces around the path: no substitution."""
    if target.recipe != "rp2350":
        tcl = (f"program {{{elf}}} " + ("verify " if verify else "")
               + ("reset " if reset else "") + "exit")
        return openocd_cmd(probe_serial, target, [tcl], interface, khz)
    commands = ["init", RP2350_SELECT, f"program {{{elf}}}" + (" verify" if verify else "")]
    if reset:
        # program's own `reset` is `poll off` then `reset run`. Caught: after a flash of
        # the other architecture the bootrom switches ARCHSEL and reboots within about
        # 1 ms, while openocd is still inside its reset proc, so the reset can report an
        # error although the new image boots. The caught error is echoed as a line-start
        # marker so the hand tool can warn; rig-run relies on the banner, which a reset
        # that really failed leaves missing.
        commands += ["poll off", RP2350_FINAL_RESET]
    return openocd_cmd(probe_serial, target, [*commands, "shutdown"], interface, khz)


def detect_chip(probe_serial: str, candidates: tuple[Target, ...] = RP_CANDIDATES, log=None,
                interface: str = DEFAULT_INTERFACE, khz: int | None = None,
                budget_s: float = OPENOCD_MAX_S, pump: Pump | None = None) -> str:
    """The dut behind this probe. Tries the candidates in order, all within one
    budget, and identifies the chip from the first one that answers.

    RP2350 answers SWD DPv3, RP2040 DPv2 multidrop; the wrong script fails with
    'Failed to connect multidrop', which does not look like 'wrong chip'.

    The core name in openocd's examine line names the dut, which may be
    another candidate's: stm32f4x.cfg connects to an F7 too, and the caller
    reports the mismatch against the registry. Without that line an RP
    candidate stands for itself (the DP version already told them apart, and
    a RISC-V core prints no such line); a target with core_required raises.

    `reset halt` (spec §4.3): the old image stays halted from detection until
    program, so it cannot print a fresh-looking banner after t_flash. Residual
    risk: whether the halt persists after openocd's shutdown is a hardware
    check (spec §12). If it does not, an old image that reboots by itself
    between t_flash and program's own halt could still emit a banner that
    looks fresh."""
    log = log or _log
    deadline = time.monotonic() + budget_s
    failed = []
    cmds = detect_cmds(probe_serial, candidates, interface, khz)
    for i, (target, cmd) in enumerate(zip(candidates, cmds), 1):
        rc, out = _run(cmd, deadline - time.monotonic(), pump, "detect", i, len(candidates))
        if m := _NOT_HALTED.search(out):
            # The chip answered: falling through would blame power or wiring.
            raise FlashError(f"{target.dut} answered but {m.group(1)} did not halt:\n{out}")
        if rc == 0:
            return _identify(target, out, log)
        log.info("  %s does not answer", target.dut)
        failed.append((target.dut, out))
    # Every attempt's output: openocd's own diagnosis of a failed rp2350 reset
    # would otherwise hide behind rp2040's "Failed to connect multidrop".
    raise FlashError(f"no known chip behind probe {probe_serial}: is the DUT "
                     f"powered and SWD connected?"
                     + "".join(f"\n--- {dut}:\n{out}" for dut, out in failed))


def _identify(target: Target, out: str, log) -> str:
    """The dut behind the answering candidate `target`, from openocd's output."""
    if m := _CORE_LINE.search(out):
        core = m.group(1)
        dut = core_owner(core)
        if dut is None:
            raise FlashError(f"{target.dut} answered with core {core}, "
                             f"which no known target has:\n{out}")
    elif target.core_required:
        raise FlashError(f"{target.dut} answered but openocd named no core, "
                         f"so the family is unknown:\n{out}")
    else:
        dut, core = target.dut, "?"
    if active := _ACTIVE_CORE.search(out):          # only the rp2350 recipe echoes it
        arch = "RISC-V" if ".rv" in active.group(1) else "Arm"
        log.info("chip detected: %s (%s, old image halted)", dut, arch)
    else:
        log.info("chip detected: %s (%s)", dut, core)
    return dut


def program(elf: pathlib.Path, probe_serial: str, target: Target, retries: int = 2, log=None,
            interface: str = DEFAULT_INTERFACE, khz: int | None = None,
            verify: bool = True, reset: bool = True,
            budget_s: float = OPENOCD_MAX_S, pump: Pump | None = None) -> str | None:
    """verify/reset off is for the hand tool (flash.py) only, e.g. to attach a
    debugger to the freshly flashed, still halted chip. rig-run keeps both.
    All attempts and the pauses between them share budget_s. A returned text
    (possibly empty) says the rp2350 final reset reported an error; the image is
    flashed (and verified, when verify is on) either way."""
    log = log or _log
    cmd = program_cmd(elf, probe_serial, target, interface, khz, verify, reset)
    deadline = time.monotonic() + budget_s
    attempts = retries + 1
    out = ""
    for attempt in range(1, attempts + 1):
        rc, out = _run(cmd, deadline - time.monotonic(), pump, "flash", attempt, attempts)
        if rc == 0:
            log.info("flashed %s via probe %s (%s)", elf.name, probe_serial, target.dut)
            m = _RESET_UNCONFIRMED.search(out)
            return m.group(1) if m else None
        log.warning("openocd failed (attempt %d/%d)", attempt, attempts)
        if attempt < attempts:
            _pause(min(RETRY_PAUSE_S, max(0.0, deadline - time.monotonic())), pump)
    raise FlashError(f"flashing {elf.name} failed after {attempts} attempts:\n{out}")


class OpenocdFlasher:
    """One rig's probe and chip. detect tries `candidates` in order, program
    flashes `target`. rig-run runs both; the selftest dry-run prints their
    argv and runs the config check."""

    def __init__(self, probe_serial: str, target: Target, candidates: tuple[Target, ...],
                 interface: str = DEFAULT_INTERFACE, log=None):
        self.probe_serial, self.target, self.candidates = probe_serial, target, candidates
        self.interface, self.log = interface, log

    @classmethod
    def from_entry(cls, entry: RigEntry, log=None) -> OpenocdFlasher:
        """RP rigs keep detecting over both RP chips; STM32 rigs try only their
        own target. openocd_target replaces only the rig's own cfg: the other
        RP attempt keeps its stock cfg."""
        own = TARGETS[entry.dut]
        if entry.openocd_target is not None:
            own = dataclasses.replace(own, cfg=entry.openocd_target)
        if entry.dut in DETECT_ORDER:
            candidates = tuple(own if d == entry.dut else TARGETS[d] for d in DETECT_ORDER)
        else:
            candidates = (own,)
        return cls(entry.probe_serial, own, candidates, entry.openocd_interface, log)

    def detect(self, budget_s: float = OPENOCD_MAX_S, pump: Pump | None = None) -> str:
        return detect_chip(self.probe_serial, self.candidates, self.log, self.interface,
                           budget_s=budget_s, pump=pump)

    def program(self, elf: pathlib.Path, budget_s: float = OPENOCD_MAX_S,
                pump: Pump | None = None) -> None:
        program(elf, self.probe_serial, self.target, log=self.log, interface=self.interface,
                budget_s=budget_s, pump=pump)

    def detect_cmds(self) -> list[list[str]]:
        return detect_cmds(self.probe_serial, self.candidates, self.interface)

    def program_cmd(self, elf: pathlib.Path) -> list[str]:
        return program_cmd(elf, self.probe_serial, self.target, self.interface)

    def config_check_cmds(self) -> list[list[str]]:
        """openocd parses the interface and target cfgs and exits before `init`,
        so neither the probe nor the chip is touched."""
        return [openocd_cmd(self.probe_serial, t, ["shutdown"], self.interface)
                for t in self.candidates]
