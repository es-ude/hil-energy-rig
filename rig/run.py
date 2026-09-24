"""rig-run: (rig-id, job-dir) -> measurement -> results/ (spec §6).

Knows nothing about the queue. Hand-invocable:
    uv run rig-run --rig rig-a --registry /srv/rig/registry/rigs.toml <job-dir>
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import pathlib
import sys
import time

from . import __version__, results
from .backends import Backend, get_backend
from .capture import Capture
from .channels import aggregate_rows, channel_rows, write_channels_csv
from .devices import DeviceNotFound
from .logging_setup import file_logger
from .manifest import Manifest, ManifestError, elf_path, load_manifest
from .profiles import get_profile
from .profiles.train_steps.analysis import AnalysisError
from .registry import RegistryError, RigEntry, load_registry
from .signals import SAMPLE_RATE_HZ, VDD_V, energy_uJ, has_activity
from .spool import read_job
from .uart import FirmwareSpec, SpecError, parse_banner

SETTLE_S = 1.0        # power-on -> SWD; shorter fails with 'multidrop' errors
BANNER_S = 2.0        # time to collect boot + spec after the post-flash reset
WARMUP_S = 1.0        # first samples after start are discarded
TAIL_S = 0.3          # UART lines still arriving after the last repeat are logged too
DEFAULT_REGISTRY = "/srv/rig/registry/rigs.toml"
EXPECTED_SYS_CLK_KHZ = {"rp2350": 150000, "rp2040": 125000}
if os.environ.get("RIG_RUN_FAST"):          # tests only: skip hardware settle waits
    SETTLE_S = BANNER_S = 0.0
    WARMUP_S = 0.2


class RunError(RuntimeError):
    pass


def check_spec(spec: FirmwareSpec, manifest: Manifest, entry: RigEntry) -> None:
    """Manifest = submitter's claim; spec line = flashed firmware's truth.
    Core part only; what a channel must mean is the profile's validate()."""
    if spec.chip != entry.dut:
        raise RunError(f"firmware reports chip {spec.chip}, rig {entry.rig_id} is {entry.dut}")
    if spec.config is not None and spec.config != manifest.config_id:
        raise RunError(f"firmware config {spec.config} but manifest config_id "
                       f"{manifest.config_id}: wrong or stale .elf?")
    exp = EXPECTED_SYS_CLK_KHZ.get(entry.dut)
    if exp and abs(spec.sys_clk_khz - exp) > exp * 0.01:
        raise RunError(f"sys_clk {spec.sys_clk_khz} kHz, expected {exp} kHz for {entry.dut}")
    for ch, name in spec.channels.items():
        if entry.logic_map and f"d{ch}" not in entry.logic_map:
            raise RunError(f"firmware names D{ch} ({name}) but rig "
                           f"{entry.rig_id} has no D{ch} wired (logic_map)")


def _now() -> str:
    return dt.datetime.now().replace(microsecond=0).isoformat()


def run_job(entry: RigEntry, job_dir: pathlib.Path, backend: Backend,
            log: logging.Logger) -> None:
    manifest = load_manifest(job_dir)
    if manifest.rig_id and manifest.rig_id != entry.rig_id:
        raise RunError(f"job pinned to {manifest.rig_id}, running on {entry.rig_id}")
    if manifest.dut != entry.dut:
        raise RunError(f"job wants {manifest.dut}, rig {entry.rig_id} is {entry.dut}")
    elf = elf_path(job_dir, manifest)
    res_dir = job_dir / "results"
    if res_dir.is_symlink():
        raise RunError("results/ is a symlink; refusing to write through it")
    res_dir.mkdir(exist_ok=True)
    try:                                    # ValueError: kaputtes job.toml (TOMLDecodeError)
        job_id = read_job(job_dir).get("job_id")
    except (OSError, ValueError):
        job_id = None
    meta: dict = {
        "job_id": job_id, "rig_id": entry.rig_id, "dut": entry.dut,
        "wiring": entry.wiring, "probe_serial": entry.probe_serial,
        "ppk2_serial": entry.ppk2_serial, "backend": backend.name,
        "rigd_version": __version__, "sample_rate_hz": SAMPLE_RATE_HZ,
        "vdd_v": VDD_V, "elf": manifest.elf, "git_sha": manifest.git_sha,
        "config_id": manifest.config_id, "seconds_per_repeat": manifest.seconds_per_repeat,
        "repeats": manifest.repeats, "n_steps": manifest.n_steps,
        "timeout_s": manifest.timeout_s, "started": _now(),
    }                                       # write_meta drops n_steps=None
    if entry.logic_map:                     # Verdrahtung mitschreiben: sonst ist im
        meta["logic_map"] = dict(entry.logic_map)   # Nachhinein nicht klar, was Dn war
    try:
        import ppk2_api  # noqa: F401
        from importlib.metadata import version
        meta["ppk2_api_version"] = version("ppk2-api")
    except Exception:                       # noqa: BLE001 - fake backends need none
        pass

    err = backend.health(entry)             # 2. preflight
    if err:
        raise RunError(f"preflight: {err}")

    profile = get_profile(manifest.profile)
    ch_rows: list[dict] = []
    uart_lines: list[tuple[str, str, str]] = []

    def keep(phase: str, lines: list[str], stamps: list[float]) -> None:
        for line, t in zip(lines, stamps):
            uart_lines.append((phase, dt.datetime.fromtimestamp(t).isoformat(timespec="milliseconds"), line))
    # 1./8. meter + uart are context managers: stop + output off + close on
    # every exit path (Ppk2Rig.close does exactly that).
    try:
        with backend.meter(entry) as meter, backend.uart(entry) as uart:
            meter.power_off()
            log.info("power on, settle %.1f s", SETTLE_S)          # 3.
            meter.power_on()
            time.sleep(SETTLE_S)
            uart.drain()
            flasher = backend.flasher(entry)
            chip = flasher.detect()
            if chip != entry.dut:
                raise RunError(f"detected chip {chip}, registry says {entry.rig_id} is {entry.dut}")
            flasher.program(elf)
            log.info("flashed %s", elf.name)
            banner = uart.read_for(BANNER_S)                          # 4.
            keep("banner", banner, uart.stamps())
            try:
                spec = parse_banner(banner)
            except SpecError:
                log.error("banner did not parse; %d UART line(s) received: %r",
                          len(banner), banner[:12])
                raise
            check_spec(spec, manifest, entry)
            profile.validate(spec, manifest)
            meta.update(chip=spec.chip, sys_clk_khz=spec.sys_clk_khz,
                        dwt_cyccnt=spec.dwt_cyccnt, firmware=spec.name,
                        config=spec.config, profile=profile.NAME,
                        channels={f"D{n}": v for n, v in sorted(spec.channels.items())})
            log.info("firmware %s: chip=%s clk=%d kHz channels=%s profile=%s",
                     spec.name, spec.chip, spec.sys_clk_khz, spec.channels, profile.NAME)

            meter.start()                                             # 5.
            # Start guard (#18): a trigger channel without edges means no logic-port
            # VCC. A slow trigger has no edge in the first slice, so keep listening
            # for up to one repeat before blaming the wiring. Everything collected
            # here is warm-up and discarded. No named channel at all is a pure power
            # capture: one slice of warm-up, no guard.
            trg = profile.trigger(spec)
            if trg is None and spec.channels:
                trg = min(spec.channels)
            waited = 0.0
            uart.start()
            while True:
                _, bits = meter.collect(WARMUP_S)
                waited += WARMUP_S
                if trg is None or has_activity(bits, trg):
                    break
                if waited >= manifest.seconds_per_repeat:
                    raise RunError(f"D{trg} shows no edges within {waited:.2g} s: "
                                   "check logic-port VCC (pin 36 -> PPK2 VCC), or the trigger "
                                   f"channel is quiet longer than one repeat "
                                   f"({manifest.seconds_per_repeat} s)")
            keep("warmup", uart.stop(), uart.stamps())
            for rep in range(manifest.repeats):                       # 6.
                uart.start()
                cur, bits = meter.collect(manifest.seconds_per_repeat)
                lines = uart.stop()
                results.write_trace(res_dir / f"trace_{rep}.npz", cur, bits)
                ch_rows += channel_rows(cur, bits, spec.channels, rep)
                keep(str(rep), lines, uart.stamps())
                log.info("repeat %d: %d samples, E=%.3f uJ, I=%.1f uA, %d UART lines",
                         rep, len(cur), energy_uJ(cur), float(cur.mean()) if len(cur) else 0.0,
                         len(lines))
            meter.stop()
            keep("tail", uart.read_for(TAIL_S), uart.stamps())     # what the DUT said after the last repeat
    finally:
        if uart_lines:      # a failed job keeps what the DUT said: wiring diagnosis
            try:
                results.write_uart_csv(res_dir / "uart.csv", uart_lines)
            except OSError as e:
                if sys.exc_info()[0] is None:      # success path: losing uart.csv IS the error
                    raise
                log.error("uart.csv not written: %s", e)   # keep the job's own error

    # 7. Core results first: a failing profile leaves traces, uart.csv,
    # channels.csv and the generic meta.toml behind.
    write_channels_csv(res_dir / "channels.csv", ch_rows + aggregate_rows(ch_rows))
    meta["finished"] = _now()
    results.write_meta(res_dir / "meta.toml", meta)
    for w in profile.analyze(Capture(spec, manifest, res_dir, manifest.repeats), meta, log):
        log.warning("%s", w)
    results.write_meta(res_dir / "meta.toml", meta)


def _setup_log(job_dir: pathlib.Path) -> logging.Logger:
    if (job_dir / "results").is_symlink():
        raise RunError("results/ is a symlink; refusing to write through it")
    (job_dir / "results").mkdir(exist_ok=True)
    return file_logger("rig-run", job_dir / "results" / "run.log")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rig-run", description=__doc__)
    ap.add_argument("job_dir", type=pathlib.Path)
    ap.add_argument("--rig", default=os.environ.get("RIG_ID"), help="rig id (env RIG_ID)")
    ap.add_argument("--registry", type=pathlib.Path,
                    default=pathlib.Path(os.environ.get("RIG_REGISTRY", DEFAULT_REGISTRY)))
    args = ap.parse_args(argv)
    if not args.rig:
        ap.error("--rig or RIG_ID required")
    log = logging.getLogger("rig-run")      # bis _setup_log das Joblog anhaengt
    try:
        log = _setup_log(args.job_dir)
        entry = load_registry(args.registry).get(args.rig)
        run_job(entry, args.job_dir, get_backend(entry), log)
        return 0
    except DeviceNotFound as e:
        log.error("device not found: %s", e)
        return 3
    # RuntimeError deckt RunError/FlashError/SpoolError/ProfileError und die
    # nackten RuntimeErrors der Hardware-Schicht ab (Ppk2Rig.open, SerialUart.stop);
    # die uebrigen sind ValueError-Nachfahren. DeviceNotFound (auch ein
    # RuntimeError) faengt die Klausel darueber ab und bleibt rc=3.
    except (RuntimeError, RegistryError, ManifestError, SpecError,
            AnalysisError) as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        log.error("interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
