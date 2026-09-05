"""rigctl submit -> rigd claims -> rig-run -> done/energy.csv, without hardware."""
import os
import signal
import subprocess
import sys
import time

import pytest

from rig.results import read_energy_csv

REG = '''
[rig-f]
dut = "rp2350"
probe_serial = "P"
ppk2_serial = "K"
wiring = 2
backend = "fake"
'''
MANIFEST = '''
[firmware]
elf = "fw.elf"
git_sha = "deadbeef"
config_id = "har_float32"
[rig]
dut = "rp2350"
[measurement]
n_steps = 10
repeats = 2
timeout_s = {timeout}
seconds_per_repeat = 0.3
'''


@pytest.fixture
def world(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    (tmp_path / "rigs.toml").write_text(REG)
    hook_out = tmp_path / "hook.log"
    cfg = tmp_path / "rigd.toml"
    cfg.write_text(
        f'spool = "{spool}"\nregistry = "{tmp_path / "rigs.toml"}"\n'
        f'log = "{tmp_path / "rigd.log"}"\npoll_s = 0.1\nhealth_retry_s = 0.3\n'
        f'fail_streak = 1\n'
        f'notify_hook = "sh -c \'echo $1 $2 >> {hook_out}\' hook"\n')
    env = dict(os.environ, RIG_CONFIG=str(cfg), RIG_FAKE_MODE="ok",
               RIG_RUN_FAST="1", RIG_FAKE_OFF_LOG=str(tmp_path / "off.log"))
    return tmp_path, spool, env, hook_out


def rigctl(env, *args):
    return subprocess.run([sys.executable, "-m", "rig.ctl", *args], env=env,
                          capture_output=True, text=True)


def start_rigd(env):
    return subprocess.Popen([sys.executable, "-m", "rig.daemon"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def bundle(spool, timeout=60):
    b = spool / "staging" / "leo" / "b"
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(MANIFEST.format(timeout=timeout))
    (b / "fw.elf").write_bytes(b"\x7fELF")
    return b


def wait_state(env, jid, state, timeout=30):
    t_end = time.monotonic() + timeout
    while time.monotonic() < t_end:
        out = rigctl(env, "status", jid).stdout
        if out.startswith(state):
            return True
        time.sleep(0.2)
    return False


def test_full_chain_done(world):
    tmp, spool, env, _ = world
    d = start_rigd(env)
    try:
        time.sleep(0.5)                       # rigd creates the layout
        r = rigctl(env, "submit", str(bundle(spool)))
        assert r.returncode == 0, r.stderr
        jid = r.stdout.strip()
        assert wait_state(env, jid, "done")
        rows = read_energy_csv(spool / "done" / jid / "results" / "energy.csv")
        assert any(row["repeat"] == "agg" and row["phase"] == "window" for row in rows)
        assert "rig-f" in rigctl(env, "list").stdout
        assert "off rig-f" in (tmp / "off.log").read_text()
    finally:
        d.send_signal(signal.SIGTERM)
        d.wait(timeout=10)


def test_full_chain_timeout_and_notify(world):
    tmp, spool, env, hook_out = world
    env = dict(env, RIG_FAKE_MODE="hang")
    d = start_rigd(env)
    try:
        time.sleep(0.5)
        jid = rigctl(env, "submit", str(bundle(spool, timeout=1))).stdout.strip()
        assert wait_state(env, jid, "failed")
        assert "timeout" in (spool / "failed" / jid / "error.txt").read_text()
        assert "off rig-f" in (tmp / "off.log").read_text()
        time.sleep(0.3)
        assert "failures rig-f" in hook_out.read_text()      # fail_streak = 1
    finally:
        d.send_signal(signal.SIGTERM)
        d.wait(timeout=10)


def test_full_chain_health_notify(world):
    tmp, spool, env, hook_out = world
    env = dict(env, RIG_FAKE_MODE="unhealthy")
    d = start_rigd(env)
    try:
        time.sleep(0.5)
        jid = rigctl(env, "submit", str(bundle(spool))).stdout.strip()
        time.sleep(1.0)
        assert rigctl(env, "status", jid).stdout.startswith("queued")
        assert hook_out.read_text().count("unhealthy rig-f") == 1     # debounced
    finally:
        d.send_signal(signal.SIGTERM)
        d.wait(timeout=10)
