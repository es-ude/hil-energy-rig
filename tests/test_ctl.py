import pathlib

import pytest

from rig import ctl
from rig.spool import Spool, read_job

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
