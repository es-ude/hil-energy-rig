"""rigctl submit -> rigd claims -> rig-run (fake backend) -> done/ | failed/,
without hardware (spec §1 success criteria, §10)."""
import os
import shlex
import signal
import subprocess
import sys
import time
import tomllib

import pytest
import tomli_w

from rig.channels import SCHEMA, read_channels_csv
from rig.signals import N_SIGNALS, signal_name
from rig.trace import TRACE_FILES, open_trace
from tests._elf import write_elf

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
config_id = "e2e_cfg"
[rig]
dut = "rp2350"
[measurement]
{measurement}
'''
SIGNALS = [signal_name(n) for n in range(N_SIGNALS)]
RIG = "rig-f"


@pytest.fixture
def world(tmp_path):
    spool = tmp_path / "spool"
    (tmp_path / "rigs.toml").write_text(REG)
    hook_out = tmp_path / "hook.log"
    mode_file = tmp_path / "fake.mode"
    mode_file.write_text("ok")
    # rig-run inherits rigd's environment, so a per-job fake mode needs a level
    # of indirection: the wrapper reads the mode file at every spawn. "$0" is
    # this interpreter, "$@" the --rig/--registry/job-dir arguments rigd appends.
    wrapper = (f'RIG_FAKE_MODE="$(cat {shlex.quote(str(mode_file))})" '
               'exec "$0" -m rig.run "$@"')
    cfg = tmp_path / "rigd.toml"
    cfg.write_text(tomli_w.dumps({
        "spool": str(spool),
        "registry": str(tmp_path / "rigs.toml"),
        "log": str(tmp_path / "rigd.log"),
        "poll_s": 0.1,
        "health_retry_s": 0.3,
        "fail_streak": 1,
        "notify_hook": f"sh -c 'echo $1 $2 >> {hook_out}' hook",
        "rig_run": ["sh", "-c", wrapper, sys.executable],
    }))
    # RIG_FAKE_MODE here is rigd's own (health sweep); rig-run gets the file's.
    env = dict(os.environ, RIG_CONFIG=str(cfg), RIG_FAKE_MODE="ok",
               RIG_RUN_FAST="1", RIG_FAKE_OFF_LOG=str(tmp_path / "off.log"))
    return tmp_path, spool, env, hook_out


def set_mode(tmp, mode):
    """Fake mode of the NEXT rig-run spawn (read at claim time)."""
    (tmp / "fake.mode").write_text(mode)


def rigctl(env, *args):
    return subprocess.run([sys.executable, "-m", "rig.ctl", *args], env=env,
                          capture_output=True, text=True)


def start_rigd(env):
    # No PIPEs: a chatty daemon would otherwise wedge on a full, unread pipe.
    return subprocess.Popen([sys.executable, "-m", "rig.daemon"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop_rigd(d):
    # 20 s: a test failing mid-job leaves a child that rigd's shutdown gives
    # TERM_GRACE_S before SIGKILL; teardown must not time out on top of that.
    d.send_signal(signal.SIGTERM)
    try:
        d.wait(timeout=20)
    except subprocess.TimeoutExpired:
        d.kill()
        d.wait()


def wait_for(pred, timeout=30.0, what="condition"):
    t_end = time.monotonic() + timeout
    while time.monotonic() < t_end:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out after {timeout:g} s waiting for {what}")


def wait_ready(spool, timeout=10.0):
    """Block until rigd's ensure_layout() has created the spool directories."""
    wait_for(lambda: (spool / "queue").is_dir(), timeout, "rigd spool layout")


def contents(path):
    """Text of path, or "" if it was never created -- keeps the real assert visible."""
    return path.read_text() if path.exists() else ""


def measurement(max_duration_s=10, timeout_s=30, **extra):
    vals = dict(max_duration_s=max_duration_s, timeout_s=timeout_s, **extra)
    return "\n".join(f"{k} = {v!r}" for k, v in vals.items())


def bundle(spool, name="b", arch="arm", **ms):
    b = spool / "staging" / "leo" / name
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(MANIFEST.format(measurement=measurement(**ms)))
    write_elf(b / "fw.elf", arch)
    return b


def submit(env, b):
    r = rigctl(env, "submit", str(b))
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def wait_finished(spool, jid, state, timeout=30.0):
    wait_for(lambda: (spool / state / jid).is_dir(), timeout, f"{jid} in {state}/")
    return spool / state / jid


def rig_jobs(spool):
    """Job dirs still under running/<rig>/ -- empty means the rig is free."""
    d = spool / "running" / RIG
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def meta_of(job_dir):
    return tomllib.loads((job_dir / "results" / "meta.toml").read_text())


def assert_generic_results(job_dir):
    """channels.csv + meta speak the generic signal names, all eight, consistently."""
    rows = read_channels_csv(job_dir / "results" / "channels.csv")
    assert [r["signal"] for r in rows] == SIGNALS + ["total"]
    assert {r["schema"] for r in rows} == {SCHEMA}
    meta = meta_of(job_dir)
    assert set(meta["signals"]) == set(SIGNALS)
    driven_csv = {r["signal"]: r["driven"] == "yes" for r in rows if r["signal"] != "total"}
    assert driven_csv == {k: v["driven"] for k, v in meta["signals"].items()}
    assert rows[-1]["e_high_total_uJ"] != ""            # total row always filled (§8.1)
    return rows, meta


def test_generic_job_ends_by_end_request(world):
    tmp, spool, env, _ = world
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = submit(env, bundle(spool, max_duration_s=10, timeout_s=30))
        job = wait_finished(spool, jid, "done")
        rows, meta = assert_generic_results(job)
        assert meta["end_reason"] == "end"
        assert meta["job_status"] == "ok"
        assert meta["arch"] == "arm"
        assert meta["start_mode"] == "uart"
        assert meta["backend"] == "fake"
        assert 0 < meta["duration_s"] < 10
        actions = [e["action"] for e in meta["events"]]
        assert "start" in actions and "end" in actions
        assert actions.index("start") < actions.index("end")
        assert (job / "results" / "uart.csv").is_file()
        assert rigctl(env, "status", jid).stdout.startswith("done")
        r = rigctl(env, "check", jid)
        assert r.returncode == 0, r.stdout + r.stderr
        assert f"off {RIG}" in contents(tmp / "off.log")
        assert rig_jobs(spool) == []
    finally:
        stop_rigd(d)


def test_riscv_job_records_its_arch(world):
    _, spool, env, _ = world
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = submit(env, bundle(spool, arch="riscv", max_duration_s=10, timeout_s=30))
        assert meta_of(wait_finished(spool, jid, "done"))["arch"] == "riscv"
    finally:
        stop_rigd(d)


def test_no_end_ends_by_max_duration(world):
    tmp, spool, env, _ = world
    set_mode(tmp, "no-end")
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = submit(env, bundle(spool, max_duration_s=1.0, timeout_s=30))
        job = wait_finished(spool, jid, "done")
        rows, meta = assert_generic_results(job)
        assert meta["end_reason"] == "max_duration"
        assert meta["job_status"] == "ok"
        assert not meta.get("ended_by_wall_clock", False)
        # The max_duration_s end is sample-exact (§5.1): 1.0 s = 100 000 samples.
        assert meta["duration_s"] == pytest.approx(1.0, abs=1e-5)
        cur, bits, _ = open_trace(job / "results")
        assert len(cur) == len(bits) == 100_000
        assert rows[-1]["t_high_total_us"] == pytest.approx(1_000_000.0)
        r = rigctl(env, "check", jid)
        assert r.returncode == 0, r.stdout + r.stderr
        assert f"off {RIG}" in contents(tmp / "off.log")
        assert rig_jobs(spool) == []
    finally:
        stop_rigd(d)


def test_no_start_fails_within_timeout_then_rig_runs_next_job(world):
    tmp, spool, env, hook_out = world
    set_mode(tmp, "no-start")
    timeout_s = 2
    d = start_rigd(env)
    try:
        wait_ready(spool)
        t_submit = time.monotonic()
        jid = submit(env, bundle(spool, "nostart", max_duration_s=10, timeout_s=timeout_s))
        job = wait_finished(spool, jid, "failed", timeout=timeout_s + 30)
        # Ended by rig-run's own deadline, not rigd's watchdog (timeout_s + 60 s):
        # bounded overhead = interpreter start, claim poll, cleanup; the margin
        # absorbs a loaded CI host and stays far below the watchdog.
        assert time.monotonic() - t_submit < timeout_s + 20
        assert f"no measurement start within timeout_s={timeout_s}" in \
            contents(job / "results" / "run.log")
        meta = meta_of(job)
        assert meta["end_reason"] == "error"
        assert meta["job_status"] == "error"
        assert (job / "results" / "uart.csv").is_file()        # kept for diagnosis (§1)
        assert "boot," in contents(job / "results" / "uart.csv")
        assert f"off {RIG}" in contents(tmp / "off.log")
        assert rig_jobs(spool) == []
        wait_for(lambda: f"failures {RIG}" in contents(hook_out), 5.0,
                 "failure notification")                      # fail_streak = 1

        # Same rigd, same rig: the next job is claimed and runs to done.
        set_mode(tmp, "ok")
        jid2 = submit(env, bundle(spool, "next", max_duration_s=10, timeout_s=30))
        job2 = wait_finished(spool, jid2, "done")
        assert meta_of(job2)["end_reason"] == "end"
        assert rig_jobs(spool) == []
    finally:
        stop_rigd(d)


def test_cancel_mid_measure(world):
    tmp, spool, env, _ = world
    set_mode(tmp, "no-end")
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = submit(env, bundle(spool, max_duration_s=60, timeout_s=30))
        res = spool / "running" / RIG / jid / "results"
        wait_for(lambda: (res / ".measuring").is_file(), 30.0, "measurement start")
        # >= 32k float32 samples on disk: the partial trace below is non-trivial.
        cur_file = res / TRACE_FILES[0]
        wait_for(lambda: cur_file.is_file() and cur_file.stat().st_size > 128 * 1024,
                 10.0, "trace data")
        (tmp / "off.log").write_text("")      # every 'off' from here on is the cancel's
        r = rigctl(env, "cancel", jid)
        assert r.returncode == 0, r.stderr
        assert "cancel requested" in r.stdout
        job = wait_finished(spool, jid, "failed", timeout=20)
        assert "canceled" in contents(job / "error.txt")
        meta = meta_of(job)
        # rig-run handled SIGTERM itself; a SIGKILL would have left "incomplete".
        assert meta["end_reason"] == "canceled"
        assert meta["job_status"] == "canceled"
        assert f"off {RIG}" in contents(tmp / "off.log")
        cur, bits, _ = open_trace(job / "results")
        assert len(cur) == len(bits) > 0
        assert rig_jobs(spool) == []
        assert rigctl(env, "status", jid).stdout.startswith("failed")
    finally:
        stop_rigd(d)


@pytest.mark.parametrize("extra, hint", [
    ({"repeats": 2, "seconds_per_repeat": 2.0}, "one span per job; set max_duration_s"),
    ({"n_steps": 10}, "analysis profiles were removed; the rig is generic"),
    ({"profile": "none"}, "analysis profiles were removed; the rig is generic"),
])
def test_submit_refuses_old_manifest(world, extra, hint):
    tmp, spool, env, _ = world
    b = spool / "staging" / "leo" / "old"
    b.mkdir(parents=True)
    if "repeats" in extra:
        # The pre-0.5 format verbatim: no max_duration_s at all. The rejected
        # key must win over "missing max_duration_s" (spec §3: name the replacement).
        ms = "\n".join(f"{k} = {v!r}" for k, v in dict(timeout_s=60, **extra).items())
    else:
        ms = measurement(max_duration_s=10, timeout_s=60, **extra)
    (b / "manifest.toml").write_text(MANIFEST.format(measurement=ms))
    (b / "fw.elf").write_bytes(b"\x7fELF")
    r = rigctl(env, "submit", str(b))           # validate_bundle refuses before the spool
    assert r.returncode == 2
    assert r.stderr.startswith("submit refused:")
    assert hint in r.stderr
    assert b.is_dir() and not (b / "job.toml").exists()       # bundle untouched
    # Refused before the spool: no queue/ entry, nothing created besides the bundle.
    assert [p.relative_to(spool).as_posix() for p in sorted(spool.rglob("*"))] == [
        "staging", "staging/leo", "staging/leo/old", "staging/leo/old/fw.elf",
        "staging/leo/old/manifest.toml"]


def test_full_chain_health_notify(world):
    tmp, spool, env, hook_out = world
    env = dict(env, RIG_FAKE_MODE="unhealthy")
    d = start_rigd(env)
    try:
        wait_ready(spool)
        jid = submit(env, bundle(spool))
        # Genuine wall-clock wait: the startup health sweep plus at least one
        # health_retry_s (0.3 s) retry must have come and gone by now.
        time.sleep(1.0)
        assert rigctl(env, "status", jid).stdout.startswith("queued")
        # Exactly once thanks to _healthy's `last is None` gate in rigd -- the
        # Notifier does not debounce it, transition events use a unique key.
        assert contents(hook_out).count(f"unhealthy {RIG}") == 1
    finally:
        stop_rigd(d)
