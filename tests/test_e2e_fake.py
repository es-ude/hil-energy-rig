"""rigctl submit -> rigd claims -> rig-run -> done/energy.csv, without hardware."""
import os
import signal
import subprocess
import sys
import time

import pytest

from rig.profiles.train_steps.energy import read_energy_csv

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
seconds_per_repeat = 2.0
'''


@pytest.fixture
def world(tmp_path):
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
    # No PIPEs: a chatty daemon would otherwise wedge on a full, unread pipe.
    return subprocess.Popen([sys.executable, "-m", "rig.daemon"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop_rigd(d):
    d.send_signal(signal.SIGTERM)
    try:
        d.wait(timeout=10)
    except subprocess.TimeoutExpired:
        d.kill()
        d.wait()


def wait_ready(spool, timeout=10.0):
    """Block until rigd's ensure_layout() has created the spool directories."""
    t_end = time.monotonic() + timeout
    while time.monotonic() < t_end:
        if (spool / "queue").is_dir():
            return
        time.sleep(0.05)
    raise AssertionError("rigd did not create the spool layout")


def contents(path):
    """Text of path, or "" if it was never created -- keeps the real assert visible."""
    return path.read_text() if path.exists() else ""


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
        wait_ready(spool)
        r = rigctl(env, "submit", str(bundle(spool)))
        assert r.returncode == 0, r.stderr
        jid = r.stdout.strip()
        assert wait_state(env, jid, "done")
        rows = read_energy_csv(spool / "done" / jid / "results" / "energy.csv")
        assert any(row["repeat"] == "agg" and row["phase"] == "window" for row in rows)
        r = rigctl(env, "check", jid)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "rig-f" in rigctl(env, "list").stdout
        assert "off rig-f" in contents(tmp / "off.log")
    finally:
        stop_rigd(d)


def test_full_chain_batch_eight(world):
    tmp, spool, env, _ = world
    # No RIG_RUN_FAST: fast mode shortens rig-run's D0 warmup to 0.2 s, and at
    # batch 8 D0 stays high for the first 365 ms of the trace -- no edge, so the
    # logic-VCC guard would abort the run. The production 1.0 s warmup spans the
    # 415 ms period. Costs one settle second, nothing else.
    env = {k: v for k, v in env.items() if k != "RIG_RUN_FAST"}
    env["RIG_FAKE_BATCH"] = "8"
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = rigctl(env, "submit", str(bundle(spool))).stdout.strip()
        assert wait_state(env, jid, "done")
        rows = read_energy_csv(spool / "done" / jid / "results" / "energy.csv")
        fwd = next(r for r in rows if r["repeat"] == "agg" and r["phase"] == "forward")
        opt = next(r for r in rows if r["repeat"] == "agg" and r["phase"] == "optim")
        assert fwd["n"] == 80 and opt["n"] == 10 and fwd["cyc"] == 300000.0
        r = rigctl(env, "check", jid)
        assert r.returncode == 0, r.stdout + r.stderr
    finally:
        stop_rigd(d)


def test_full_chain_timeout_and_notify(world):
    tmp, spool, env, hook_out = world
    env = dict(env, RIG_FAKE_MODE="hang")
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = rigctl(env, "submit", str(bundle(spool, timeout=1))).stdout.strip()
        assert wait_state(env, jid, "failed")
        assert "timeout" in (spool / "failed" / jid / "error.txt").read_text()
        assert "off rig-f" in contents(tmp / "off.log")
        time.sleep(0.3)
        assert "failures rig-f" in contents(hook_out)         # fail_streak = 1
    finally:
        stop_rigd(d)


def test_full_chain_health_notify(world):
    tmp, spool, env, hook_out = world
    env = dict(env, RIG_FAKE_MODE="unhealthy")
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = rigctl(env, "submit", str(bundle(spool))).stdout.strip()
        # Genuine wall-clock wait: the startup health sweep plus at least one
        # health_retry_s (0.3 s) retry must have come and gone by now.
        time.sleep(1.0)
        assert rigctl(env, "status", jid).stdout.startswith("queued")
        # Exactly once thanks to _healthy's `last is None` gate in rigd -- the
        # Notifier does not debounce it, transition events use a unique key.
        assert contents(hook_out).count("unhealthy rig-f") == 1
    finally:
        stop_rigd(d)
