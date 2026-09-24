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
import statistics
import sys
import time

from . import __version__, analysis, results
from .backends import Backend, get_backend
from .devices import DeviceNotFound
from .logging_setup import file_logger
from .manifest import Manifest, ManifestError, elf_path, load_manifest
from .registry import RegistryError, RigEntry, load_registry
from .spool import read_job
from .profiles.train_steps.records import TrainSpec, parse_wins, phase_cycles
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


def check_spec(spec: FirmwareSpec, ts: TrainSpec, manifest: Manifest, entry: RigEntry) -> None:
    """Manifest = submitter's claim; spec line = flashed firmware's truth."""
    if spec.chip != entry.dut:
        raise RunError(f"firmware reports chip {spec.chip}, rig {entry.rig_id} is {entry.dut}")
    if ts.steps_per_window != manifest.n_steps:
        raise RunError(f"firmware steps_per_window={ts.steps_per_window} but "
                       f"manifest n_steps={manifest.n_steps}: wrong or stale .elf?")
    if ts.batch < 1:              # divisor of the per-phase occurrence counts
        raise RunError(f"firmware reports batch={ts.batch}, must be >= 1")
    if spec.config is not None and spec.config != manifest.config_id:
        raise RunError(f"firmware config {spec.config} but manifest config_id "
                       f"{manifest.config_id}: wrong or stale .elf?")
    exp = EXPECTED_SYS_CLK_KHZ.get(entry.dut)
    if exp and abs(spec.sys_clk_khz - exp) > exp * 0.01:
        raise RunError(f"sys_clk {spec.sys_clk_khz} kHz, expected {exp} kHz for {entry.dut}")
    for ch, name in spec.channels.items():
        key = f"d{ch}"
        if entry.logic_map and key not in entry.logic_map:
            raise RunError(f"firmware uses marker D{ch} ({name}) but rig "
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
        "rigd_version": __version__, "sample_rate_hz": analysis.SAMPLE_RATE_HZ,
        "vdd_v": analysis.VDD_V, "elf": manifest.elf, "git_sha": manifest.git_sha,
        "config_id": manifest.config_id, "seconds_per_repeat": manifest.seconds_per_repeat,
        "repeats": manifest.repeats, "n_steps": manifest.n_steps,
        "timeout_s": manifest.timeout_s, "started": _now(),
    }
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

    repeat_results: list[analysis.RepeatResult] = []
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
            ts = TrainSpec.of(spec)
            check_spec(spec, ts, manifest, entry)
            meta.update(chip=spec.chip, sys_clk_khz=spec.sys_clk_khz,
                        dwt_cyccnt=spec.dwt_cyccnt, firmware=spec.name,
                        steps_per_window=ts.steps_per_window,
                        config=spec.config, batch=ts.batch,
                        markers={k: f"D{v}" for k, v in ts.markers.items()})
            log.info("firmware %s: chip=%s clk=%d kHz steps=%d markers=%s",
                     spec.name, spec.chip, spec.sys_clk_khz, ts.steps_per_window, ts.markers)

            meter.start()                                             # 5.
            # D0 guard (#18): a window longer than WARMUP_S has no edge in the first
            # slice, so keep listening for up to one repeat before blaming the wiring;
            # a window longer than a repeat could not yield the >= 3 windows check
            # needs anyway. Everything collected here is warm-up and discarded.
            d0 = ts.markers[analysis.WINDOW]
            waited = 0.0
            uart.start()
            while True:
                _, bits = meter.collect(WARMUP_S)
                waited += WARMUP_S
                if analysis.has_activity(bits, d0):
                    break
                if waited >= manifest.seconds_per_repeat:
                    raise RunError(f"D{d0} shows no edges within {waited:.2g} s: "
                                   "check logic-port VCC (pin 36 -> PPK2 VCC), or the window is "
                                   f"longer than one repeat ({manifest.seconds_per_repeat} s)")
            keep("warmup", uart.stop(), uart.stamps())
            losses_first: list[float] = []
            losses_last: list[float] = []
            accs_first: list[float] = []
            accs_last: list[float] = []
            for rep in range(manifest.repeats):
                uart.start()
                cur, bits = meter.collect(manifest.seconds_per_repeat)
                lines = uart.stop()
                wins = parse_wins(lines)
                uart_us = statistics.median(w.us for w in wins) if wins else None
                # No cycle counter (RP2040): the firmware sends zeros, which are not
                # measurements. Leave cyc empty instead of failing rigctl check.
                cyc = (phase_cycles(wins, ts.steps_per_window, ts.batch, ts.markers)
                       if spec.dwt_cyccnt else {})
                r = analysis.analyze_repeat(cur, bits, ts.markers,          # 6.
                                            ts.steps_per_window, rep, uart_us, cyc)
                with_loss = [w.loss for w in wins if w.loss is not None]
                if with_loss:
                    losses_first.append(with_loss[0])
                    losses_last.append(with_loss[-1])
                with_acc = [w.acc for w in wins if w.acc is not None]
                if with_acc:
                    accs_first.append(with_acc[0])
                    accs_last.append(with_acc[-1])
                results.write_trace(res_dir / f"trace_{rep}.npz", cur, bits)
                repeat_results.append(r)
                keep(str(rep), lines, uart.stamps())
                log.info("repeat %d: %d windows, E_step=%.3f uJ, I=%.1f uA, "
                         "uart dt %+.3f %%, %d samples", rep, r.windows, r.e_step_uJ,
                         r.i_mean_uA, r.uart_dt_pct, r.samples)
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

    for w in results.uart_warnings(repeat_results):
        log.warning("%s", w)
    results.write_energy_csv(res_dir / "energy.csv", repeat_results)       # 7.
    if losses_first:
        meta["loss_first"], meta["loss_last"] = losses_first, losses_last
    if accs_first:                          # information only; rigctl check does not judge it
        meta["acc_first"], meta["acc_last"] = accs_first, accs_last
    meta["finished"] = _now()
    results.write_meta(res_dir / "meta.toml", meta)
    agg = analysis.aggregate(repeat_results)
    log.info("aggregate: E_step=%.3f uJ over %d repeats", agg.e_step_uJ, len(repeat_results))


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
    # RuntimeError deckt RunError/FlashError/SpoolError und die nackten
    # RuntimeErrors der Hardware-Schicht ab (Ppk2Rig.open, SerialUart.stop);
    # die uebrigen sind ValueError-Nachfahren. DeviceNotFound (auch ein
    # RuntimeError) faengt die Klausel darueber ab und bleibt rc=3.
    except (RuntimeError, RegistryError, ManifestError, SpecError,
            analysis.AnalysisError) as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        log.error("interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
