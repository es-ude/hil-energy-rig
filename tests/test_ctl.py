import os
import pathlib
import sys
import pwd

import numpy as np
import pytest

from rig.profiles.train_steps import analysis as A
from rig import ctl
from rig import results as R
from rig.profiles.train_steps import energy as E
from rig.spool import Spool, read_job
from rig.synth import MARKERS, build_period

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
n_steps = 10
repeats = 1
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
    (b / "fw.elf").write_bytes(b"\x7fELF")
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


def _write_energy_csv(path: pathlib.Path, repeats=2):
    """A synthetic trace that hits the selftest bands exactly (see test_results)."""
    cur, bits = build_period()
    idle = np.zeros(5000, dtype=np.uint8)
    cur = np.concatenate([np.full(5000, 20000.0), cur])
    bits = np.concatenate([idle, bits])
    cur, bits = np.tile(cur, 3), np.tile(bits, 3)
    path.parent.mkdir(parents=True, exist_ok=True)
    E.write_energy_csv(path, [A.analyze_repeat(cur, bits, MARKERS, 10, i, 50000)
                              for i in range(repeats)])


def _write_channels_csv(path: pathlib.Path, repeats=2):
    """channels.csv of the same synthetic trace: D0..D7 signatures (synth)."""
    from rig.channels import aggregate_rows, channel_rows, write_channels_csv
    from rig.synth import NAMES
    cur, bits = build_period()
    cur, bits = np.tile(cur, 4), np.tile(bits, 4)
    rows = [r for i in range(repeats) for r in channel_rows(cur, bits, NAMES, i)]
    write_channels_csv(path, rows + aggregate_rows(rows))


def _fake_daemon(spool: Spool, ok=True):
    """One spool transition per (monkeypatched) sleep: claim, then finish."""
    def step(_seconds):
        if queued := spool.queued():
            spool.claim(queued[0].job_id, "rig-f", wiring=1)
        elif running := spool.running_jobs():
            if ok:
                _write_energy_csv(running[0].path / "results" / "energy.csv")
                _write_channels_csv(running[0].path / "results" / "channels.csv")
            spool.finish("rig-f", running[0].job_id, ok, None if ok else "flash failed")
    return step


def _elf(tmp_path) -> str:
    p = tmp_path / "rig_selftest.elf"
    p.write_bytes(b"\x7fELF")
    return str(p)


def test_selftest_passes(env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--repeats", "2"]) == 0
    out = capsys.readouterr().out
    assert "PASSED" in out and "rig-f" in out


def test_selftest_reports_failed_job(env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env, ok=False))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path)]) == 1
    assert "flash failed" in capsys.readouterr().err


def test_selftest_rejects_bad_repeats(env, tmp_path, capsys):
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--repeats", "0"]) == 2
    assert "--repeats" in capsys.readouterr().err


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
    (build / "rig_selftest-rp2350.elf").write_bytes(b"\x7fELF2")
    (build / "rig_selftest-rp2350.elf.stamp").write_text("v0.2.9 2026-09-15T12:00:00\n")
    assert ctl.main(["selftest", "rig-f", "--repeats", "2"]) == 0
    out = capsys.readouterr().out
    assert "selftest elf " in out and "v0.2.9 2026-09-15T12:00:00" in out
    jid = out.split("selftest job ")[1].split()[0]
    assert (env.done / jid / "rig_selftest.elf").read_bytes() == b"\x7fELF2"


def test_spool_permission_error_is_a_message_not_a_traceback(env, capsys):
    """A user not (yet) in rigusers gets told what to do, exit 2."""
    env.queue.chmod(0o000)
    try:
        assert ctl.main(["list"]) == 2
    finally:
        env.queue.chmod(0o700)
    assert "rigusers" in capsys.readouterr().err


META_TOML = ('steps_per_window = 10\nsys_clk_khz = 150000\nbatch = 1\n'
             '[markers]\nwindow = "D0"\nforward = "D1"\nbackward = "D2"\noptim = "D3"\n')


def test_check_passes_on_done_job(env, capsys):
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    env.claim(jid, "rig-f", wiring=1)
    d = env.finish("rig-f", jid, ok=True)
    _write_energy_csv(d / "results" / "energy.csv")
    (d / "results" / "meta.toml").write_text(META_TOML)
    (d / "results" / "uart.csv").write_text("repeat,line\n")
    assert ctl.main(["check", jid]) == 0
    assert "check PASSED" in capsys.readouterr().out


def test_check_reports_problems_and_unknown(env, capsys):
    assert ctl.main(["check", "nope"]) == 2
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    env.claim(jid, "rig-f", wiring=1)
    env.finish("rig-f", jid, ok=False, error="x")
    assert ctl.main(["check", jid]) == 1
    assert "job is failed" in capsys.readouterr().out


def _done_job_with_results(env, capsys, name, meta: str) -> tuple[str, pathlib.Path]:
    ctl.main(["submit", str(bundle(env, name))])
    jid = capsys.readouterr().out.strip()
    env.claim(jid, "rig-f", wiring=1)
    d = env.finish("rig-f", jid, ok=True)
    _write_energy_csv(d / "results" / "energy.csv")
    (d / "results" / "meta.toml").write_text(meta)
    return jid, d


def test_check_lists_problems_of_an_implausible_job(env, capsys):
    """batch = 8 wants 80 forward passes per window, the trace has 10."""
    jid, _ = _done_job_with_results(env, capsys, "b8", META_TOML.replace("batch = 1", "batch = 8"))
    assert ctl.main(["check", jid]) == 1
    out = capsys.readouterr().out
    assert f"check FAILED for {jid}:" in out and "forward: 10 per window, expected 80" in out


def test_check_on_corrupt_results_is_a_message_not_a_traceback(env, capsys):
    """Same norm as the spool permission error: a broken results file must not
    escape as a traceback. An empty repeat cell used to reach sorted()."""
    jid, d = _done_job_with_results(env, capsys, "bad", META_TOML)
    energy = d / "results" / "energy.csv"
    energy.write_text(energy.read_text() + "2,,window,3,1,1,1,1,,\n")
    (d / "results" / "uart.csv").write_text('repeat,line\n0,"win,0,10,1,2"\n0\n')
    assert ctl.main(["check", jid]) == 1
    assert "cannot read results" in capsys.readouterr().err


def test_check_dispatches_on_profile_none(env, capsys):
    """profile none: only channels.csv is judged; no energy.csv needed."""
    from rig.channels import aggregate_rows, channel_rows, write_channels_csv
    ctl.main(["submit", str(bundle(env))])
    jid = capsys.readouterr().out.strip()
    env.claim(jid, "rig-f", wiring=1)
    d = env.finish("rig-f", jid, ok=True)
    (d / "results").mkdir(exist_ok=True)
    (d / "results" / "meta.toml").write_text('profile = "none"\n')
    assert ctl.main(["check", jid]) == 1
    assert "channels.csv missing" in capsys.readouterr().out
    cur, bits = build_period()
    rows = channel_rows(cur, bits, {}, 0)
    write_channels_csv(d / "results" / "channels.csv", rows + aggregate_rows(rows))
    assert ctl.main(["check", jid]) == 0


def test_selftest_fails_on_a_swapped_wire(env, tmp_path, capsys, monkeypatch):
    """channels.csv decides too: D5 and D6 swapped -> FAILED naming both."""
    orig = _write_channels_csv

    def swapped(path, repeats=2):
        orig(path, repeats)
        text = path.read_text().splitlines()
        rows = [l.split(",") for l in text]
        for r in rows[1:]:
            if r[2] in ("D5", "D6"):
                r[6] = {"D5": "3000.0", "D6": "2000.0"}[r[2]]
        path.write_text("\n".join(",".join(r) for r in rows) + "\n")
    monkeypatch.setattr(sys.modules[__name__], "_write_channels_csv", swapped)
    monkeypatch.setattr(ctl.time, "sleep", _fake_daemon(env))
    assert ctl.main(["selftest", "rig-f", "--elf", _elf(tmp_path), "--repeats", "2"]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "D5" in out and "D6" in out
