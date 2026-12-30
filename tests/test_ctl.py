import datetime as dt
import os
import pathlib
import pwd
import types

import numpy as np
import pytest

from rig import ctl
from rig.channels import read_channels_csv, write_channels_csv
from rig.check import stream_gap_tol_ms
from rig.manifest import load_manifest
from rig.spool import Spool
from rig.trace import TRACE_FILES
from tests._elf import elf_header, write_elf
from tests._results import span, write_result

REG = '''
[rig-f]
dut = "rp2350"
probe_serial = "P"
ppk2_serial = "K"
wiring = 1
backend = "fake"
'''
MANIFEST = '''
[firmware]
elf = "fw.elf"
git_sha = "abc"
config_id = "c"
[rig]
dut = "rp2350"
[measurement]
max_duration_s = 10
timeout_s = 60
'''


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "rigs.toml").write_text(REG)
    cfg = tmp_path / "rigd.toml"
    cfg.write_text(f'spool = "{tmp_path / "spool"}"\nregistry = "{tmp_path / "rigs.toml"}"\n'
                   f'log = "{tmp_path / "rigd.log"}"\n')
    monkeypatch.setenv("RIG_CONFIG", str(cfg))
    monkeypatch.setattr(ctl, "current_user", lambda: "leo")
    spool = Spool(tmp_path / "spool")
    spool.ensure_layout()
    return spool


def bundle(spool: Spool, name="b") -> pathlib.Path:
    b = spool.staging / "leo" / name
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(MANIFEST)
    write_elf(b / "fw.elf")
    return b


def test_submit_and_list(env, capsys):
    b = bundle(env)
    assert ctl.main(["submit", str(b)]) == 0
    jid = capsys.readouterr().out.strip()
    assert jid.split("-")[2] == "leo"
    assert (env.queue / jid / "fw.elf").exists()
    assert ctl.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "queued" in out and jid in out


def test_submit_invalid(env, capsys):
    b = bundle(env)
    (b / "fw.elf").unlink()
    assert ctl.main(["submit", str(b)]) == 2
    assert "fw.elf" in capsys.readouterr().err
    assert b.exists()                       # nothing moved


def test_status_and_cancel_queued(env, capsys):
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    assert ctl.main(["status", jid]) == 0
    assert "queued" in capsys.readouterr().out
    assert ctl.main(["cancel", jid]) == 0
    assert (env.failed / jid / "error.txt").exists()
    assert ctl.main(["status", jid]) == 0
    out = capsys.readouterr().out
    assert "failed" in out and "canceled" in out


def test_cancel_running_writes_request(env, capsys):
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    run_dir = env.claim(jid, "rig-f", wiring=1)
    assert ctl.main(["cancel", jid]) == 0
    assert env.cancel_requested(run_dir) is not None


def test_cancel_foreign_job_needs_force(env, capsys, monkeypatch):
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    monkeypatch.setattr(ctl, "current_user", lambda: "someone")
    assert ctl.main(["cancel", jid]) == 1
    assert "leo" in capsys.readouterr().err
    assert ctl.main(["cancel", "--force", jid]) == 0


def test_status_unknown(env, capsys):
    assert ctl.main(["status", "nope"]) == 1


def _fake_daemon(spool: Spool, ok=True, results=write_result):
    """One spool transition per (monkeypatched) sleep, one job at a time like
    rigd on a single rig: finish the running job, else claim the next."""
    def step(_seconds):
        if running := spool.running_jobs():
            job = running[0]
            if ok:
                results(job.path / "results")
            spool.finish("rig-f", job.job_id, ok, None if ok else "flash failed")
        elif queued := spool.queued():
            spool.claim(queued[0].job_id, "rig-f", wiring=1)
    return step


def _elf(tmp_path) -> str:
    p = tmp_path / "rig_selftest.elf"
    write_elf(p)
    return str(p)


def test_selftest_passes(env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "3"]) == 0
    out = capsys.readouterr().out
    assert "PASSED" in out and "rig-f" in out
    assert "run 3/3" in out and out.count("sync start ") == 3
    assert "positive = the cut lies later" in out
    assert len(list(env.done.iterdir())) == 3


def test_selftest_default_is_five_runs(env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path)]) == 0
    assert len(list(env.done.iterdir())) == 5


def test_selftest_runs_are_pinned_single_span_jobs(env, tmp_path, capsys):
    """--wait 0: nothing runs; the queue shows what was submitted."""
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "2",
                     "--wait", "0"]) == 1
    assert "gave up after 0s" in capsys.readouterr().err
    queued = env.queued()
    assert len(queued) == 2
    for info in queued:
        m = load_manifest(info.path)
        assert m.rig_id == "rig-f" and m.max_duration_s == 10 and m.timeout_s == 60


def test_selftest_reports_failed_jobs(env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env, ok=False))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "2"]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "job failed: flash failed" in out
    assert "no run delivered a signal 7 energy" in out


def test_selftest_rejects_bad_runs(env, tmp_path, capsys):
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "0"]) == 2
    assert "--runs" in capsys.readouterr().err


def test_selftest_repeats_option_is_gone(env, tmp_path):
    with pytest.raises(SystemExit) as e:
        ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--repeats", "2"])
    assert e.value.code == 2


def test_selftest_single_run_skips_the_spread(env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "1"]) == 0
    assert "spread not checked" in capsys.readouterr().out


def test_selftest_unknown_rig_and_missing_elf(env, tmp_path, capsys):
    assert ctl.main(["selftest", "nope", "--elf", _elf(tmp_path)]) == 2
    assert "nope" in capsys.readouterr().err
    assert ctl.main(["selftest", "rig-f", "--elf", str(tmp_path / "gone.elf")]) == 2
    assert "not found" in capsys.readouterr().err


def test_selftest_unwritable_staging_is_refused(env, tmp_path, capsys):
    env.staging.chmod(0o500)                 # bundle build must not traceback
    try:
        assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path)]) == 2
    finally:
        env.staging.chmod(0o700)
    assert "refused" in capsys.readouterr().err


def test_selftest_aborted_submit_cancels_queued_runs(env, tmp_path, capsys, monkeypatch):
    """All runs or none: a failure on run 2 takes run 1 back out of the queue."""
    real = ctl.write_selftest_bundle
    calls = []

    def flaky(dest, elf, entry):
        calls.append(dest)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(dest, elf, entry)
    monkeypatch.setattr(ctl, "write_selftest_bundle", flaky)
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "3"]) == 2
    assert "disk full" in capsys.readouterr().err
    assert env.queued() == []
    failed = list(env.failed.iterdir())
    assert len(failed) == 1
    assert "selftest submit aborted" in (failed[0] / "error.txt").read_text()


def test_selftest_fails_on_a_swapped_wire(env, tmp_path, capsys, monkeypatch):
    """channels.csv decides: signal 5 and 6 widths swapped -> FAILED naming both."""
    def swapped(res):
        write_result(res)
        rows = read_channels_csv(res / "channels.csv")
        by = {r["signal"]: r for r in rows}
        by["signal 5"]["t_high_us"], by["signal 6"]["t_high_us"] = (
            by["signal 6"]["t_high_us"], by["signal 5"]["t_high_us"])
        write_channels_csv(res / "channels.csv", rows)
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env, results=swapped))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "2"]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "signal 5: pulse" in out and "signal 6: pulse" in out


def test_selftest_fails_on_spread_across_runs(env, tmp_path, capsys, monkeypatch):
    factors = iter([1.0, 1.02, 0.98])
    cur, bits = span()

    def scaled(res):
        write_result(res, cur=cur * np.float32(next(factors)), bits=bits)
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env, results=scaled))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "3"]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "signal 7 e_high spread" in out


def test_current_user_ignores_spoofed_environment(monkeypatch):
    """The name becomes the job dir and part of the elf path rig-run hands to
    openocd's Tcl, so it must come from pwd, never from $USER/$LOGNAME."""
    real = pwd.getpwuid(os.getuid()).pw_name
    monkeypatch.setenv("LOGNAME", "pwn}; puts HACKED; {")
    monkeypatch.setenv("USER", "pwn}; puts HACKED; {")
    monkeypatch.setenv("LNAME", "pwn}; puts HACKED; {")
    assert ctl.current_user() == real


def test_status_labels_notes_on_done_jobs_as_note_not_error(env, capsys):
    """spool.finish writes error.txt for a successful job too when it has
    something to note (job.toml lost mid-run). That is a note, not a failure."""
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    run_dir = env.claim(jid, "rig-f", wiring=1)
    (run_dir / "job.toml").unlink()
    env.finish("rig-f", jid, ok=True)
    assert ctl.main(["status", jid]) == 0
    out = capsys.readouterr().out
    assert out.startswith("done") and "note:" in out and "error:" not in out


def test_status_labels_failed_jobs_as_error(env, capsys):
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    env.claim(jid, "rig-f", wiring=1)
    env.finish("rig-f", jid, ok=False, error="flash failed")
    assert ctl.main(["status", jid]) == 0
    out = capsys.readouterr().out
    assert "error:     flash failed" in out and "note:" not in out


def test_selftest_default_elf_is_per_dut(env, tmp_path, capsys, monkeypatch):
    """No --elf: rig_selftest-<dut>.elf from the build dir. A bare
    rig_selftest.elf is not accepted (two DUT types share the bench); the error
    names what was looked for, a run prints which elf it flashes."""
    build = tmp_path / "build"
    monkeypatch.setattr(ctl, "DEFAULT_SELFTEST_DIR", build)
    assert ctl.main(["selftest", "rig-f"]) == 2
    assert "rig_selftest-rp2350.elf" in capsys.readouterr().err
    build.mkdir()
    (build / "rig_selftest.elf").write_bytes(b"\x7fELF")
    assert ctl.main(["selftest", "rig-f"]) == 2
    capsys.readouterr()
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    write_elf(build / "rig_selftest-rp2350.elf", tail=b"2")
    (build / "rig_selftest-rp2350.elf.stamp").write_text("v0.2.9 2026-09-15T12:00:00\n")
    assert ctl.main(["selftest", "rig-f", "--runs", "2"]) == 0
    out = capsys.readouterr().out
    assert "selftest elf " in out and "v0.2.9 2026-09-15T12:00:00" in out
    done = list(env.done.iterdir())
    assert len(done) == 2
    assert all((d / "rig_selftest.elf").read_bytes() == elf_header() + b"2" for d in done)


def test_spool_permission_error_is_a_message_not_a_traceback(env, capsys):
    """A user not (yet) in rigusers gets told what to do, exit 2."""
    env.queue.chmod(0o000)
    try:
        assert ctl.main(["list"]) == 2
    finally:
        env.queue.chmod(0o700)
    assert "rigusers" in capsys.readouterr().err


def _finished_job(env, capsys, name="b", ok=True) -> tuple[str, pathlib.Path]:
    ctl.main(["submit", str(bundle(env, name))])
    jid = capsys.readouterr().out.strip()
    env.claim(jid, "rig-f", wiring=1)
    return jid, env.finish("rig-f", jid, ok=ok, error=None if ok else "x")


def test_check_passes_on_done_job(env, capsys):
    jid, d = _finished_job(env, capsys)
    write_result(d / "results")
    assert ctl.main(["check", jid]) == 0
    out = capsys.readouterr().out
    assert "check PASSED" in out and "note:" not in out


def test_check_reports_problems_and_unknown(env, capsys):
    assert ctl.main(["check", "nope"]) == 2
    jid, _ = _finished_job(env, capsys, ok=False)
    assert ctl.main(["check", jid]) == 1
    assert "job is failed" in capsys.readouterr().out


def test_check_incomplete_failed_job_names_the_readable_length(env, capsys):
    jid, d = _finished_job(env, capsys, ok=False)
    write_result(d / "results", meta={"end_reason": "incomplete", "job_status": "error"})
    assert ctl.main(["check", jid]) == 1
    out = capsys.readouterr().out
    assert "job is failed" in out
    assert f"incomplete (process killed); trace readable up to {len(span()[0])} samples" in out


def test_check_earlier_version_is_not_checkable(env, capsys):
    jid, d = _finished_job(env, capsys)
    (d / "results").mkdir(exist_ok=True)
    (d / "results" / "meta.toml").write_text('profile = "none"\nsteps_per_window = 10\n')
    assert ctl.main(["check", jid]) == 1
    assert "result from an earlier rig version; not checkable" in capsys.readouterr().out


def test_check_lists_problems_of_a_bad_span(env, capsys):
    jid, d = _finished_job(env, capsys)
    write_result(d / "results", meta={"end_reason": "error", "job_status": "error",
                                      "error": "meter stalled", "start_cut_clamped_ms": 3.5,
                                      "stream_gap_ms": 25.0})
    assert ctl.main(["check", jid]) == 1
    out = capsys.readouterr().out
    assert f"check FAILED for {jid}:" in out
    for msg in ("end_reason = error: meter stalled", "job_status = error",
                "start cut clamped by 3.5 ms", "stream gap +25.0 ms"):
        assert msg in out


def test_check_stream_gap_tolerance_grows_with_the_span(env, capsys):
    assert stream_gap_tol_ms(2.0) == 20.0 and stream_gap_tol_ms(3600.0) == pytest.approx(360.0)
    jid, d = _finished_job(env, capsys)
    write_result(d / "results", meta={"stream_gap_ms": -25.0})
    assert ctl.main(["check", jid]) == 1
    assert "stream gap -25.0 ms" in capsys.readouterr().out


def test_check_missing_files_and_old_channels_schema(env, capsys):
    jid, d = _finished_job(env, capsys)
    res = d / "results"
    write_result(res)
    (res / "uart.csv").unlink()
    rows = read_channels_csv(res / "channels.csv")
    for r in rows:
        r["schema"] = 1
    write_channels_csv(res / "channels.csv", rows)
    assert ctl.main(["check", jid]) == 1
    out = capsys.readouterr().out
    assert "results/uart.csv missing" in out and "channels.csv schema 1, expected 2" in out


def test_check_passes_after_retention_pruned_the_trace(env, capsys):
    """rigd's trace_retention_days deletes both trace files of old jobs; the job
    stays checkable from channels.csv, meta.toml and uart.csv."""
    jid, d = _finished_job(env, capsys)
    write_result(d / "results")
    for name in TRACE_FILES:
        (d / "results" / name).unlink()
    assert ctl.main(["check", jid]) == 0
    out = capsys.readouterr().out
    assert "check PASSED" in out and "note: raw trace pruned (trace_retention_days)" in out


@pytest.mark.parametrize("gone", TRACE_FILES)
def test_check_fails_when_one_trace_file_is_missing(env, capsys, gone):
    jid, d = _finished_job(env, capsys)
    write_result(d / "results")
    (d / "results" / gone).unlink()
    assert ctl.main(["check", jid]) == 1
    out = capsys.readouterr().out
    assert f"check FAILED for {jid}:" in out and f"results/{gone} missing" in out


def test_check_notes_do_not_fail(env, capsys):
    """A driven signal without edges, an ignored duplicate start and a reboot
    are worth a look, not a failed check (spec §8.1, §9)."""
    jid, d = _finished_job(env, capsys)
    cur, bits = span()
    write_result(d / "results", cur=cur, bits=bits & np.uint8(0xFF ^ (1 << 3)),
                 events=(("pre", "!rig,start", "start"),
                         ("measure", "!rig,start", "ignored:duplicate start"),
                         ("measure", "boot,rig_selftest,chip=rp2350", "reboot"),
                         ("measure", "!rig,end", "end")))
    assert ctl.main(["check", jid]) == 0
    out = capsys.readouterr().out
    assert "check PASSED" in out
    assert "note: signal 3: driven but no edges" in out
    assert "note: uart: ignored:duplicate start x1" in out and "note: uart: reboot x1" in out


def test_check_on_corrupt_results_is_a_message_not_a_traceback(env, capsys):
    """Same norm as the spool permission error: a broken results file must not
    escape as a traceback."""
    jid, d = _finished_job(env, capsys)
    write_result(d / "results")
    (d / "results" / "meta.toml").write_text("end_reason = \n")
    assert ctl.main(["check", jid]) == 1
    assert "cannot read results" in capsys.readouterr().err


BAND_MISSED = "selftest_e_frame_uJ = [1e6, 2e6]\n"      # no fake run comes near it
REG_RP2040 = """
[rig-z]
dut = "rp2040"
probe_serial = "Q"
ppk2_serial = "L"
wiring = 1
backend = "fake"
"""


def test_selftest_arch_riscv_picks_its_elf(env, tmp_path, monkeypatch):
    build = tmp_path / "build"
    build.mkdir()
    monkeypatch.setattr(ctl, "DEFAULT_SELFTEST_DIR", build)
    write_elf(build / "rig_selftest-rp2350.elf", tail=b"arm")
    write_elf(build / "rig_selftest-rp2350-riscv.elf", "riscv", tail=b"rv")
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    assert ctl.main(["selftest", "rig-f", "--arch", "riscv", "--runs", "1"]) == 0
    [job] = env.done.iterdir()
    assert (job / "rig_selftest.elf").read_bytes() == elf_header("riscv") + b"rv"


def test_selftest_arch_riscv_refused_on_rp2040(env, tmp_path, capsys, monkeypatch):
    """Refused for the flag itself, before any ELF is looked for."""
    (tmp_path / "rigs.toml").write_text(REG + REG_RP2040)
    monkeypatch.setattr(ctl, "DEFAULT_SELFTEST_DIR", tmp_path / "empty")
    assert ctl.main(["selftest", "rig-z", "--arch", "riscv"]) == 2
    assert "rp2040 runs arm only" in capsys.readouterr().err


def test_selftest_riscv_elf_skips_band(env, tmp_path, capsys, monkeypatch):
    """The ELF's own architecture decides, not --arch."""
    (tmp_path / "rigs.toml").write_text(REG + BAND_MISSED)
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "1"]) == 1
    assert "outside band" in capsys.readouterr().out
    riscv = write_elf(tmp_path / "rv.elf", "riscv")
    assert ctl.main(["selftest", "rig-f", "--elf", str(riscv), "--runs", "1"]) == 0
    assert "registry band is for Arm runs" in capsys.readouterr().out


def test_selftest_unreadable_architecture_is_refused(env, tmp_path, capsys):
    junk = tmp_path / "junk.elf"
    junk.write_bytes(b"\x7fELF")
    assert ctl.main(["selftest", "rig-f", "--elf", str(junk)]) == 2
    assert "selftest elf: junk.elf is not an ELF file" in capsys.readouterr().err
    assert env.queued() == []


REG_DRY = """
[rig-p]
dut = "rp2350"
probe_serial = "R"
ppk2_serial = "M"
wiring = 1

[rig-q]
dut = "rp2040"
probe_serial = "S"
ppk2_serial = "N"
wiring = 1
"""


@pytest.fixture
def openocd(env, tmp_path, monkeypatch):
    """Real-backend rigs for --dry-run and a scripted openocd. config_check is
    faked rather than Popen: the dry-run's job is what it does with (rc, output),
    and the budget and kill around Popen are pinned in test_flash. openocd_bin
    is faked so the host's openocd (or its absence) cannot decide the result."""
    (tmp_path / "rigs.toml").write_text(REG + REG_DRY)
    state = {"result": (0, ""), "cmds": []}

    def check(cmd):
        state["cmds"].append(cmd)
        return state["result"]
    monkeypatch.setattr(ctl.flash, "openocd_bin", lambda: "openocd")
    monkeypatch.setattr(ctl.flash, "config_check", check)
    return state


def test_dry_run_submits_nothing_and_prints_both_argv(env, openocd, tmp_path, capsys):
    assert ctl.main(["selftest", "rig-p", "--dry-run", "--elf", _elf(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert env.queued() == [] and list(env.staging.iterdir()) == []
    assert "bundle: ok" in out
    assert "set USE_CORE {cm0 cm1 rv0 rv1}" in out and "init" in out      # detect
    assert "rig-active-core" in out          # the only one of these program lacks
    assert "catch {reset run}" in out and "<job>/rig_selftest.elf" in out  # program
    assert "openocd config: ok" in out
    assert [c[-1] for c in openocd["cmds"]] == ["shutdown", "shutdown"]   # both RP chips


def test_dry_run_config_failure_exits_1(env, openocd, tmp_path, capsys):
    """Only the tail of openocd's output: its banner would bury the reason."""
    openocd["result"] = (1, "\n".join(f"noise {i}" for i in range(9))
                         + "\nCan't find target/rp2350.cfg")
    assert ctl.main(["selftest", "rig-p", "--dry-run", "--elf", _elf(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "openocd config: FAIL: rp2350" in out and "Can't find target/rp2350.cfg" in out
    assert "noise 5" in out and "noise 4" not in out


def test_dry_run_openocd_missing_is_a_failed_check(env, openocd, tmp_path, capsys, monkeypatch):
    def missing():
        raise ctl.flash.FlashError("openocd not in PATH")
    monkeypatch.setattr(ctl.flash, "openocd_bin", missing)
    assert ctl.main(["selftest", "rig-p", "--dry-run", "--elf", _elf(tmp_path)]) == 1
    out = capsys.readouterr().out
    for check in ("detect argv", "program argv", "openocd config"):
        assert f"{check}: FAIL: openocd not in PATH" in out


def test_dry_run_fake_backend_runs_no_openocd(env, tmp_path, capsys, monkeypatch):
    """A fake rig has no openocd behind it: no argv is built (openocd_bin) and
    nothing runs (config_check)."""
    used = []
    monkeypatch.setattr(ctl.flash, "openocd_bin", lambda: used.append("bin") or "openocd")
    monkeypatch.setattr(ctl.flash, "config_check", lambda cmd: used.append(cmd) or (0, ""))
    assert ctl.main(["selftest", "rig-f", "--dry-run", "--elf", _elf(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert used == []
    assert "bundle: ok" in out and "openocd: skipped, backend fake" in out


def test_dry_run_reports_a_refused_bundle(env, openocd, tmp_path, capsys):
    riscv = write_elf(tmp_path / "rv.elf", "riscv")
    assert ctl.main(["selftest", "rig-q", "--dry-run", "--elf", str(riscv)]) == 1
    assert "bundle: FAIL: elf is riscv, rp2040 runs arm only" in capsys.readouterr().out
    assert env.queued() == []


def test_selftest_refused_submit_leaves_nothing_in_staging(env, tmp_path, capsys):
    """Nothing else cleans staging up."""
    (tmp_path / "rigs.toml").write_text(REG + REG_RP2040)
    riscv = write_elf(tmp_path / "rv.elf", "riscv")
    assert ctl.main(["selftest", "rig-z", "--elf", str(riscv)]) == 2
    assert "refused" in capsys.readouterr().err
    assert list(env.staging.rglob("selftest-*")) == []
    assert list(env.queue.iterdir()) == []


def test_selftest_name_collision_keeps_the_other_runs_bundle(env, tmp_path, capsys, monkeypatch):
    """Two selftests started in the same second get the same bundle name."""
    now = dt.datetime(2026, 1, 2, 3, 4, 5)
    monkeypatch.setattr(ctl, "dt", types.SimpleNamespace(
        datetime=types.SimpleNamespace(now=lambda: now)))
    other = env.staging / "leo" / "selftest-20260102-030405-1"
    other.mkdir(parents=True)
    (other / "marker").write_text("other run")
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--runs", "1"]) == 2
    assert "refused" in capsys.readouterr().err
    assert (other / "marker").is_file()
