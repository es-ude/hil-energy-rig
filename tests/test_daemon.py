import dataclasses
import datetime as dt
import logging
import os
import pathlib
import re
import signal
import subprocess
import sys
import time
import tomllib

import pytest

from rig import daemon
from rig.config import Config
from rig.daemon import Daemon, measuring_start
from rig.fake import FakeBackend
from rig.registry import parse_registry
from rig.spool import MEASURING_MARKER, Spool, read_job
from tests._elf import write_elf

ROOT = pathlib.Path(__file__).resolve().parents[1]
REG = '''
[rig-f]
dut = "rp2350"
probe_serial = "P"
ppk2_serial = "K"
wiring = 4
backend = "fake"
[rig-g]
dut = "rp2040"
probe_serial = "Q"
ppk2_serial = "L"
wiring = 1
backend = "fake"
'''
MANIFEST = '''
[firmware]
elf = "fw.elf"
git_sha = "abc"
config_id = "c"
[rig]
dut = "{dut}"
[measurement]
max_duration_s = {max_duration}
timeout_s = {timeout}
'''
MARKER_TEXT = 't_mono = 12345.678\nt_wall = "2026-10-09T10:00:01.234"\nmax_duration_s = 100\n'
# Stand-in for rig-run where a test is about rigd's process handling, not about
# rig-run: -c swallows the appended "--rig ... <job-dir>" into sys.argv. The mode
# comes from TEST_CHILD_<RIG> (e.g. TEST_CHILD_RIG_F), else TEST_CHILD:
# exit<n> = exit at once with n; sleep = default SIGTERM; stuck = ignores SIGTERM.
# It never opens the fake meter, so off.log holds rigd's force_off lines only.
CHILD = """
import os, pathlib, signal, sys, time
rig = os.environ["RIG_ID"].replace("-", "_").upper()
mode = os.environ.get("TEST_CHILD_" + rig, os.environ.get("TEST_CHILD", "sleep"))
if mode.startswith("exit"):
    sys.exit(int(mode[4:]))
if mode == "stuck":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path("child.ready").touch()
time.sleep(600)
"""


class Hook:
    def __init__(self):
        self.events = []

    def fire(self, event, rig, text, key=None):
        self.events.append((event, rig, text, key))
        return True


class Unkillable:
    """A child in uninterruptible sleep (hung USB device): poll() never sees it exit
    and wait() always times out, SIGKILL or not. No real process behind it."""
    pid = 999_999
    returncode = None

    def poll(self):
        return None

    def wait(self, timeout=None):
        raise subprocess.TimeoutExpired("rig-run", timeout)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    monkeypatch.setenv("RIG_FAKE_OFF_LOG", str(tmp_path / "off.log"))
    # make the child fast: rig-run reads these to shorten fixed waits
    monkeypatch.setenv("RIG_RUN_FAST", "1")
    # teardown's shutdown() must not spend the real 5 s on a child that ignores SIGTERM
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 0.5)
    reg_path = tmp_path / "rigs.toml"
    reg_path.write_text(REG)
    spool = Spool(tmp_path / "spool")
    spool.ensure_layout()
    cfg = Config(spool=spool.root, registry=reg_path, log=tmp_path / "rigd.log",
                 poll_s=0.05, health_retry_s=0.2, fail_streak=2)
    hook = Hook()
    d = Daemon(cfg, parse_registry(REG), spool, logging.getLogger("rigd-test"),
               backend_for=lambda e: FakeBackend(), notifier=hook)
    yield d, spool, hook, tmp_path
    d.shutdown("teardown")          # no test may leak a rig-run child into the next one


def submit(spool, name="b", timeout=60, max_duration=10, dut="rp2350", now=None):
    b = spool.staging / "leo" / name
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(
        MANIFEST.format(dut=dut, timeout=timeout, max_duration=max_duration))
    write_elf(b / "fw.elf")
    return spool.submit(b, "leo", now)      # now: FIFO order is the job id, second by second


def use_child(d, monkeypatch, mode):
    monkeypatch.setenv("TEST_CHILD", mode)
    d.cfg = dataclasses.replace(d.cfg, rig_run=[sys.executable, "-c", CHILD])


def adopt_unkillable(d, spool, now=1000.0):
    """Claim a job on rig-f and track it as if rigd had spawned an Unkillable child."""
    jid = submit(spool, "w")
    job_dir = spool.claim(jid, "rig-f", wiring=4)
    r = daemon.Running(jid, "rig-f", Unkillable(), job_dir, spawned_at=now,
                       timeout_s=600, max_duration_s=10)
    d.running["rig-f"] = r
    return jid, r


def record_killpg(monkeypatch):
    """Signals rigd sends, instead of sending them (Unkillable has no real pid)."""
    sent = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: sent.append((pid, sig)))
    return sent


def record_force_off(d, calls):
    """Wrap backend_for so every force_off appends ("off", rig, t_mono) to calls."""
    inner = d.backend_for

    def recording(entry):
        b = inner(entry)
        off = b.force_off
        b.force_off = lambda e: (calls.append(("off", e.rig_id, time.monotonic())), off(e))[1]
        return b

    d.backend_for = recording


def wait_ready(job_dir, timeout=10.0):
    """The child has installed its SIGTERM disposition (stuck) or is plainly asleep."""
    t_end = time.monotonic() + timeout
    while not (job_dir / "child.ready").exists():
        assert time.monotonic() < t_end, f"child in {job_dir} never got ready"
        time.sleep(0.01)


def run_until(d, pred, timeout=20.0, now=None):
    """Tick until pred(); now: a fixed fake tick time (None = the real clock)."""
    t_end = time.monotonic() + timeout
    while time.monotonic() < t_end:
        d.tick(now)
        if pred():
            return True
        time.sleep(0.05)
    return False


def timed_tick(d, now):
    t = time.monotonic()
    d.tick(now)
    return time.monotonic() - t


def off_lines(tmp):
    p = tmp / "off.log"
    return p.read_text().splitlines() if p.exists() else []


def test_binding_constants():
    # no world fixture here, so TERM_GRACE_S is the shipped value, not the test one
    assert (daemon.TERM_GRACE_S, daemon.KILL_WAIT_S) == (5, 5)
    assert (daemon.START_GRACE_S, daemon.POST_BASE_S, daemon.POST_FACTOR) == (60, 120, 0.25)


def test_rig_run_uses_the_shared_marker_path():
    """Writer (rig-run) and reader (rigd) of results/.measuring share one constant."""
    import rig.run
    assert rig.run.MEASURING_MARKER is MEASURING_MARKER
    assert ".measuring" not in (ROOT / "rig" / "run.py").read_text()


def test_rigd_unit_stop_timeout_covers_shutdown():
    unit = (ROOT / "deploy" / "systemd" / "rigd.service").read_text()
    m = re.search(r"^TimeoutStopSec=(\d+)$", unit, re.M)
    assert m and int(m.group(1)) == 60
    # one shared grace + kill wait + force_off (<= 10 s) for 4 rigs, serially; the
    # streak notifications come after all of that and are deliberately not counted
    assert int(m.group(1)) >= 5 + daemon.KILL_WAIT_S + 4 * 10


def test_claim_run_done(world):
    d, spool, hook, tmp = world
    jid = submit(spool)
    d.tick()
    assert spool.find(jid).state == "running" and "rig-f" in d.running
    assert run_until(d, lambda: spool.find(jid).state == "done", timeout=30)
    res = spool.done / jid / "results"
    assert (res / "channels.csv").exists() and (res / "meta.toml").exists()
    assert not (res / ".measuring").exists()      # watchdog marker is internal (#29)
    assert read_job(spool.done / jid)["wiring"] == 4
    assert d.running == {}
    # the real rig-run's FakeMeter logs its own "off rig-f" on exit; rigd's force_off is last
    assert off_lines(tmp)[-1] == "off rig-f"


def test_running_stores_manifest_limits(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    submit(spool, timeout=42, max_duration=7.5)
    d.tick(now=1000.0)
    r = d.running["rig-f"]
    assert (r.timeout_s, r.max_duration_s, r.spawned_at) == (42, 7.5, 1000.0)
    assert r.measuring_since is None and r.term_sent_at is None


def test_two_rigs_run_in_parallel(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    a = submit(spool, "a", dut="rp2350")
    b = submit(spool, "b", dut="rp2040")
    d.tick()
    assert {r.job_id for r in d.running.values()} == {a, b}


def test_dut_matching_leaves_job_queued(world):
    d, spool, hook, _ = world
    j = submit(spool, "n", dut="nrf52")
    d.tick()
    assert spool.find(j).state == "queued"


# -- watchdog, two stages (spec §5.4) -------------------------------------------

def test_watchdog_stage1_without_measurement_start(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "sleep")
    t0 = time.monotonic()
    jid = submit(spool, timeout=10, max_duration=5)
    d.tick(now=t0)
    r = d.running["rig-f"]
    limit = t0 + 10 + daemon.START_GRACE_S
    assert r.deadline() == pytest.approx(limit)
    d.tick(now=limit - 0.5)
    assert r.term_sent_at is None
    d.tick(now=limit + 0.5)
    assert r.term_sent_at == limit + 0.5
    assert run_until(d, lambda: spool.find(jid).state == "failed", now=limit + 1)
    err = (spool.failed / jid / "error.txt").read_text()
    assert "watchdog" in err and "timeout_s=10" in err
    assert off_lines(tmp) == ["off rig-f"]


def test_watchdog_stage2_runs_from_the_measuring_marker(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "sleep")
    t0 = time.monotonic()
    jid = submit(spool, timeout=10, max_duration=100)
    d.tick(now=t0)
    r = d.running["rig-f"]
    marker = spool.running / "rig-f" / jid / MEASURING_MARKER
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(MARKER_TEXT)
    w = time.time() - 3                         # rig-run started measuring 3 s ago
    os.utime(marker, (w, w))
    d.tick(now=t0 + 5)
    assert r.measuring_since == pytest.approx(t0 + 2, abs=0.5)
    allowance = 100 + daemon.POST_BASE_S + daemon.POST_FACTOR * 100       # 245 s
    assert r.deadline() == pytest.approx(r.measuring_since + allowance)
    d.tick(now=t0 + 10 + daemon.START_GRACE_S + 1)                        # stage 1 is over
    assert r.term_sent_at is None
    d.tick(now=r.deadline() - 0.5)
    assert r.term_sent_at is None
    d.tick(now=r.deadline() + 0.5)
    assert r.term_sent_at is not None and "max_duration_s=100" in r.stop_reason
    assert run_until(d, lambda: spool.find(jid).state == "failed", now=r.deadline() + 1)
    assert "watchdog" in (spool.failed / jid / "error.txt").read_text()
    assert off_lines(tmp) == ["off rig-f"]


def test_marker_seen_late_is_back_dated_once(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    t0 = time.monotonic()
    jid = submit(spool, timeout=10, max_duration=100)
    d.tick(now=t0)
    r = d.running["rig-f"]
    marker = spool.running / "rig-f" / jid / MEASURING_MARKER
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(MARKER_TEXT)
    d.tick(now=t0 + 20)
    first = r.measuring_since
    assert first == pytest.approx(t0 + 20, abs=0.5)
    w = time.time() + 1000                      # rewritten marker, clock jump: ignored
    os.utime(marker, (w, w))
    d.tick(now=t0 + 30)
    assert r.measuring_since == first


@pytest.mark.parametrize("age, expected", [
    (3.0, 97.0),          # normal: back-dated by the age
    (-50.0, 100.0),       # wall clock stepped back: not in the future
    (1e6, 90.0),          # wall clock stepped forward: not before the spawn
])
def test_measuring_start_clamps_the_wall_clock_age(age, expected):
    assert measuring_start(now=100.0, spawned_at=90.0, age_s=age) == expected


# -- two-phase stop (spec §5.3) --------------------------------------------------

def test_cancel_request_terminates(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "sleep")
    jid = submit(spool, timeout=600)
    d.tick()
    spool.request_cancel(jid, "leo asked")
    assert run_until(d, lambda: spool.find(jid).state == "failed", timeout=10)
    assert "canceled: leo asked" in (spool.failed / jid / "error.txt").read_text()
    assert off_lines(tmp) == ["off rig-f"]


def test_stuck_child_is_killed_after_grace_without_blocking_another_rig(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "exit0")
    monkeypatch.setenv("TEST_CHILD_RIG_F", "stuck")
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 5)       # fake tick times: costs nothing
    t0 = time.monotonic()
    a = submit(spool, "a", dut="rp2350")
    d.tick(now=t0)
    wait_ready(spool.running / "rig-f" / a)
    r = d.running["rig-f"]
    spool.request_cancel(a, "leo asked")
    assert timed_tick(d, t0 + 1) < 0.5                    # SIGTERM sent, nothing waited on
    assert (r.term_sent_at, r.stop_reason) == (t0 + 1, "canceled: leo asked")
    # rig-g keeps working while rig-f sits in its grace
    b = submit(spool, "b", dut="rp2040")
    assert run_until(d, lambda: spool.find(b).state == "done", now=t0 + 2)
    assert r.proc.poll() is None and r.kill_sent_at is None   # SIGTERM ignored, no KILL yet
    assert spool.find(a).state == "running"
    assert timed_tick(d, t0 + 1 + 5 - 0.1) < 0.5
    assert r.kill_sent_at is None
    assert timed_tick(d, t0 + 1 + 5) < 0.5
    assert r.kill_sent_at == t0 + 1 + 5
    assert run_until(d, lambda: spool.find(a).state == "failed", timeout=10, now=t0 + 7)
    assert r.proc.returncode == -signal.SIGKILL
    assert "canceled: leo asked" in (spool.failed / a / "error.txt").read_text()
    assert d.running == {}
    assert sorted(off_lines(tmp)) == ["off rig-f", "off rig-g"]


def test_job_is_finished_only_after_the_child_was_reaped(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "stuck")
    t0 = time.monotonic()
    jid = submit(spool, timeout=600)
    d.tick(now=t0)
    wait_ready(spool.running / "rig-f" / jid)
    spool.request_cancel(jid, "x")
    for k in range(1, 4):                       # inside the grace: still running, no force_off
        d.tick(now=t0 + k * 0.1)
    assert spool.find(jid).state == "running" and "rig-f" in d.running
    assert off_lines(tmp) == []


def test_unreaped_child_stays_running_and_gets_sigkill_every_tick(world, monkeypatch, caplog):
    """A child that survives SIGKILL (D state) is never filed while it lives: the job
    stays in running/, the rig stays occupied, and every tick sends SIGKILL again."""
    d, spool, hook, tmp = world
    sent = record_killpg(monkeypatch)
    t0 = 1000.0
    jid, r = adopt_unkillable(d, spool, now=t0)
    spool.request_cancel(jid, "leo asked")
    d.tick(now=t0 + 1)                          # SIGTERM; fixture grace is 0.5 s
    assert sent == [(Unkillable.pid, signal.SIGTERM)]
    with caplog.at_level(logging.ERROR, logger="rigd-test"):
        for t in (1.5, 2, 4, 7, 8):             # first SIGKILL at +1.5, then every tick
            d.tick(now=t0 + t)
    assert sent[1:] == [(Unkillable.pid, signal.SIGKILL)] * 5
    assert r.kill_sent_at == t0 + 1.5
    assert caplog.text.count("did not die after SIGKILL") == 1   # said once, at +7 (>= KILL_WAIT_S)
    assert spool.find(jid).state == "running" and d.running["rig-f"] is r
    assert off_lines(tmp) == []                 # no force_off while the child may hold the PPK2
    assert not [e for e in hook.events if e[0] == "failures"]
    d.running.clear()                           # no real process: nothing for teardown to stop


def test_first_stop_reason_wins(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "stuck")
    t0 = time.monotonic()
    jid = submit(spool, timeout=1)
    d.tick(now=t0)
    wait_ready(spool.running / "rig-f" / jid)
    spool.request_cancel(jid, "leo asked")
    d.tick(now=t0 + 1)
    d.tick(now=t0 + 1 + daemon.START_GRACE_S + 1)       # watchdog would fire now
    assert d.running["rig-f"].stop_reason == "canceled: leo asked"


def test_shutdown_shares_one_grace_across_stuck_children(world, monkeypatch):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "stuck")
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 1.0)
    a = submit(spool, "a", dut="rp2350")
    b = submit(spool, "b", dut="rp2040")
    d.tick()
    wait_ready(spool.running / "rig-f" / a)
    wait_ready(spool.running / "rig-g" / b)
    procs = [r.proc for r in d.running.values()]
    t = time.monotonic()
    d.shutdown("test")
    took = time.monotonic() - t
    assert 1.0 <= took < 1.8                    # one shared grace; per child would be >= 2.0
    assert [p.returncode for p in procs] == [-signal.SIGKILL] * 2
    for jid in (a, b):
        assert spool.find(jid).state == "failed"
        assert "rigd stopped (test)" in (spool.failed / jid / "error.txt").read_text()
    assert sorted(off_lines(tmp)) == ["off rig-f", "off rig-g"]
    assert d.running == {}


def test_shutdown_powers_off_every_rig_before_any_notification(world, monkeypatch):
    """force_off for all rigs and the spool moves come first; a slow notify hook runs
    only after them, so it is not part of what TimeoutStopSec has to cover."""
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "stuck")
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 0.5)
    monkeypatch.setattr(daemon, "KILL_WAIT_S", 0.5)
    a = submit(spool, "a", dut="rp2350")
    b = submit(spool, "b", dut="rp2040")
    d.tick()
    wait_ready(spool.running / "rig-f" / a)
    wait_ready(spool.running / "rig-g" / b)
    calls = []
    record_force_off(d, calls)

    class SlowHook(Hook):
        def fire(self, event, rig, text, key=None):
            calls.append(("notify", rig, time.monotonic(),
                          (spool.find(a).state, spool.find(b).state)))
            time.sleep(0.3)                     # the real hook may take up to 60 s
            return super().fire(event, rig, text, key)

    d.notifier = SlowHook()
    d.fail_streak = {"rig-f": 1, "rig-g": 1}    # this failure completes a streak on both rigs
    t = time.monotonic()
    d.shutdown("test")
    assert [c[0] for c in calls] == ["off", "off", "notify", "notify"]
    assert {c[1] for c in calls if c[0] == "off"} == {"rig-f", "rig-g"}
    last_off = max(c[2] for c in calls if c[0] == "off")
    assert last_off - t < daemon.TERM_GRACE_S + daemon.KILL_WAIT_S + 0.5
    assert all(c[3] == ("failed", "failed") for c in calls if c[0] == "notify")
    assert {e[1] for e in d.notifier.events if e[0] == "failures"} == {"rig-f", "rig-g"}
    assert d.running == {}


def test_shutdown_leaves_a_child_that_survives_sigkill_in_running(world, monkeypatch, caplog):
    """No spool.finish for a job whose child is still alive: recover() at the next
    start fails it. force_off is still attempted, the DUT must not stay powered."""
    d, spool, hook, tmp = world
    sent = record_killpg(monkeypatch)
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 0.2)
    monkeypatch.setattr(daemon, "KILL_WAIT_S", 0.2)
    jid, r = adopt_unkillable(d, spool, now=time.monotonic())
    d.fail_streak = {"rig-f": 5}                 # a filed failure would notify at once
    with caplog.at_level(logging.ERROR, logger="rigd-test"):
        d.shutdown("test")
    assert [s for _, s in sent] == [signal.SIGTERM, signal.SIGKILL]
    assert off_lines(tmp) == ["off rig-f"]
    assert spool.find(jid).state == "running"
    assert "did not die after SIGKILL" in caplog.text and jid in caplog.text
    assert not [e for e in hook.events if e[0] == "failures"]
    assert d.running == {}                      # rigd exits; nothing is tracked any more
    d.recover()                                 # the next start
    assert spool.find(jid).state == "failed"
    assert "restart" in (spool.failed / jid / "error.txt").read_text()


def test_shutdown_finishes_children_that_obey_sigterm_at_once(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 5)
    jid = submit(spool, timeout=600)
    d.tick()
    wait_ready(spool.running / "rig-f" / jid)
    t = time.monotonic()
    d.shutdown("test")
    assert time.monotonic() - t < 2.0           # no full grace for a child already gone
    assert spool.find(jid).state == "failed"


@pytest.mark.parametrize("end", ["exit0", "exit3", "cancel", "watchdog", "kill", "shutdown"])
def test_force_off_after_every_end(world, monkeypatch, end):
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, {"exit0": "exit0", "exit3": "exit3", "kill": "stuck"}.get(end, "sleep"))
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 0.2)
    t0 = time.monotonic()
    jid = submit(spool, timeout=5)
    d.tick(now=t0)
    job_dir = spool.running / "rig-f" / jid
    if end in ("cancel", "kill"):
        wait_ready(job_dir)
        spool.request_cancel(jid, "x")
    if end == "shutdown":
        d.shutdown("test")
    else:
        later = t0 + 5 + daemon.START_GRACE_S + 1 if end == "watchdog" else None
        assert run_until(d, lambda: spool.find(jid).state in ("done", "failed"), now=later)
    assert spool.find(jid).state == ("done" if end == "exit0" else "failed")
    assert off_lines(tmp) == ["off rig-f"]          # CHILD never opens the meter: rigd's line only
    assert d.running == {}


def test_cancel_reaches_rig_run_which_exits_within_grace(world, monkeypatch):
    """Real rig-run: SIGTERM sets its cancel flag, it cleans up and exits by itself."""
    d, spool, hook, tmp = world
    monkeypatch.setenv("RIG_FAKE_MODE", "no-start")
    monkeypatch.setattr(daemon, "TERM_GRACE_S", 5)
    jid = submit(spool, timeout=60)
    d.tick()
    r = d.running["rig-f"]
    uart = spool.running / "rig-f" / jid / "results" / "uart.csv"
    t_end = time.monotonic() + 20
    while not (uart.exists() and "spec," in uart.read_text()):   # WAIT_START reached
        assert time.monotonic() < t_end and r.proc.poll() is None
        time.sleep(0.05)
    spool.request_cancel(jid, "leo asked")
    assert run_until(d, lambda: spool.find(jid).state == "failed", timeout=20)
    assert r.kill_sent_at is None                 # exited inside the grace, no SIGKILL
    meta = tomllib.loads((spool.failed / jid / "results" / "meta.toml").read_text())
    assert meta["end_reason"] == "canceled"
    assert "canceled: leo asked" in (spool.failed / jid / "error.txt").read_text()
    # the real rig-run's FakeMeter logs its own "off rig-f" on exit; rigd's force_off is last
    assert off_lines(tmp)[-1] == "off rig-f"


# -- health, claim, recovery -----------------------------------------------------

def test_unhealthy_rig_notifies_once_and_keeps_job_queued(world, monkeypatch):
    d, spool, hook, _ = world
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    use_child(d, monkeypatch, "sleep")
    jid = submit(spool)
    d.tick(); d.tick(); d.tick()
    assert spool.find(jid).state == "queued"
    assert [e[0] for e in hook.events].count("unhealthy") >= 1
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    time.sleep(0.25)                       # health_retry_s
    d.tick()
    assert spool.find(jid).state == "running"
    assert ("healthy", "rig-f") in [(e[0], e[1]) for e in hook.events]


def test_failure_streak_notifies(world, monkeypatch):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "exit3")
    a = submit(spool, "a"); b = submit(spool, "b")
    assert run_until(d, lambda: spool.find(a).state == "failed" and spool.find(b).state == "failed")
    assert "rig-run exit 3" in (spool.failed / a / "error.txt").read_text()
    assert any(e[0] == "failures" and e[1] == "rig-f" for e in hook.events)


def test_tick_powers_off_and_files_before_the_streak_notification(world, monkeypatch):
    """Normal ticks notify synchronously, but only after force_off and spool.finish."""
    d, spool, hook, tmp = world
    use_child(d, monkeypatch, "exit3")
    seen = []

    class CheckingHook(Hook):
        def fire(self, event, rig, text, key=None):
            seen.append((event, rig, off_lines(tmp), spool.find(jid).state))
            return super().fire(event, rig, text, key)

    d.notifier = CheckingHook()
    d.fail_streak = {"rig-f": 1}                # this failure completes the streak
    jid = submit(spool)
    assert run_until(d, lambda: spool.find(jid).state == "failed")
    assert seen == [("failures", "rig-f", ["off rig-f"], "failed")]


def test_invalid_queued_manifest_is_failed_not_skipped(world):
    d, spool, hook, _ = world
    jid = submit(spool)
    (spool.queue / jid / "manifest.toml").write_text("this is = not toml")
    d.tick()
    assert spool.find(jid).state == "failed"
    assert "invalid manifest" in (spool.failed / jid / "error.txt").read_text()


def test_spawn_failure_fails_job_instead_of_stranding(world):
    d, spool, hook, _ = world
    d.cfg = dataclasses.replace(d.cfg, rig_run=["/nonexistent/rig-run"])
    jid = submit(spool)
    d.tick()
    assert spool.find(jid).state == "failed" and d.running == {}
    assert "cannot start" in (spool.failed / jid / "error.txt").read_text()


def test_recover_moves_stale_running_to_failed(world, tmp_path):
    d, spool, hook, tmp = world
    jid = submit(spool)
    spool.claim(jid, "rig-f", wiring=4)
    d.recover()
    assert spool.find(jid).state == "failed"
    assert "restart" in (spool.failed / jid / "error.txt").read_text()
    assert "off rig-f" in (tmp / "off.log").read_text()


def test_recover_moves_a_job_without_job_toml_to_failed(world, caplog):
    """A crash between write_job and rename leaves no readable job.toml; recover must
    still empty running/, or the ghost keeps its rig busy across every restart."""
    d, spool, hook, tmp = world
    bad = submit(spool, "bad")
    good = submit(spool, "good")
    spool.claim(bad, "rig-f", wiring=4)
    spool.claim(good, "rig-g", wiring=1)
    (spool.running / "rig-f" / bad / "job.toml").unlink()
    with caplog.at_level(logging.INFO, logger="rigd-test"):
        d.recover()                        # must not raise: one bad job, one good one
    assert spool.find(good).state == "failed"
    assert spool.find(bad).state == "failed"
    assert "recover" in caplog.text


def test_recover_survives_an_unmovable_job(world, caplog):
    d, spool, hook, tmp = world
    bad = submit(spool, "bad")
    good = submit(spool, "good")
    spool.claim(bad, "rig-f", wiring=4)
    spool.claim(good, "rig-g", wiring=1)
    (spool.failed / bad).mkdir()           # rename onto a non-empty dir: ENOTEMPTY
    (spool.failed / bad / "leftover").write_text("x")
    with caplog.at_level(logging.INFO, logger="rigd-test"):
        d.recover()                        # must not raise: one stuck job, one good one
    assert spool.find(good).state == "failed"
    assert "recover" in caplog.text


def test_health_sweep_checks_every_rig_without_queued_jobs(world, monkeypatch):
    d, spool, hook, _ = world
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    d.health_sweep()
    assert set(d.unhealthy) == {"rig-f", "rig-g"}
    assert {e[1] for e in hook.events if e[0] == "unhealthy"} == {"rig-f", "rig-g"}


def test_repeated_unhealthy_transitions_use_distinct_keys(world, monkeypatch):
    d, spool, hook, _ = world
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    d.health_sweep()
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    time.sleep(0.25)                       # health_retry_s
    d.health_sweep()
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    d.health_sweep()
    down = [e for e in hook.events if e[:2] == ("unhealthy", "rig-f")]
    assert len(down) == 2 and down[0][3] != down[1][3]
    assert ("healthy", "rig-f") in [e[:2] for e in hook.events]


def test_spawn_failure_counts_toward_failure_streak(world):
    d, spool, hook, _ = world
    d.cfg = dataclasses.replace(d.cfg, rig_run=["/nonexistent/rig-run"])
    submit(spool, "a"); submit(spool, "b")
    d.tick(); d.tick()
    assert any(e[0] == "failures" and e[1] == "rig-f" for e in hook.events)


def test_finish_survives_a_deleted_job_toml(world, monkeypatch, caplog):
    """A job whose metadata vanished (deleted job.toml, ENOSPC in write_job) must
    still leave running/ -- otherwise tick() raises on every poll forever."""
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    jid = submit(spool, timeout=600)
    d.tick()
    (spool.running / "rig-f" / jid / "job.toml").unlink()
    spool.request_cancel(jid, "leo asked")
    assert run_until(d, lambda: spool.find(jid).state == "failed", timeout=10)
    assert d.running == {}
    assert "leo asked" in (spool.failed / jid / "error.txt").read_text()


def test_finish_error_does_not_wedge_the_rig(world, monkeypatch, caplog):
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    submit(spool)
    d.tick()
    monkeypatch.setattr(spool, "finish",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("ENOSPC")))
    r = d.running["rig-f"]
    with caplog.at_level(logging.ERROR, logger="rigd-test"):
        d._finish(r, False, "boom")
    assert d.running == {}                      # the rig is free for the next job
    assert "ENOSPC" in caplog.text
    os.killpg(r.proc.pid, signal.SIGKILL)       # untracked now: the fixture cannot stop it
    r.proc.wait(timeout=5)


def test_tick_sweeps_health_with_an_empty_queue(world, monkeypatch):
    """Spec §3: a rig unplugged while nothing is queued must be noticed too."""
    d, spool, hook, _ = world
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
    probes = []
    inner = d.backend_for

    def counting(entry):
        b = inner(entry)
        health = b.health
        b.health = lambda e: (probes.append(e.rig_id), health(e))[1]
        return b

    d.backend_for = counting
    d.tick(now=100.0)
    assert {e[1] for e in hook.events if e[0] == "unhealthy"} == {"rig-f", "rig-g"}
    n = len(probes)
    d.tick(now=100.1)                           # < health_retry_s (0.2): no re-probe
    assert len(probes) == n
    d.tick(now=100.5)
    assert len(probes) > n


def test_unclaimable_job_is_failed_and_the_next_one_runs(world, monkeypatch):
    """Kimi K0: a corrupt job.toml in the OLDEST queued job blocked the rig forever."""
    d, spool, hook, _ = world
    use_child(d, monkeypatch, "sleep")
    a = submit(spool, "a", now=dt.datetime(2026, 9, 5, 12, 0, 0))
    b = submit(spool, "b", now=dt.datetime(2026, 9, 5, 12, 0, 1))
    (spool.queue / a / "job.toml").write_text("x = [")
    d.tick()                                    # a is refused ...
    d.tick()                                    # ... and b takes the rig
    assert spool.find(a).state == "failed"
    assert "claim failed" in (spool.failed / a / "error.txt").read_text()
    assert spool.find(b).state == "running" and d.running["rig-f"].job_id == b


# -- retention ---------------------------------------------------------------------

def _old_traces(spool, name="old"):
    jid = submit(spool, name)
    spool.claim(jid, "rig-f", wiring=1)
    d = spool.finish("rig-f", jid, ok=True)
    (d / "results").mkdir()
    paths = [d / "results" / f for f in
             ("trace_current_uA.npy", "trace_bits.npy", "trace_0.npz", "channels.csv")]
    for p in paths:
        p.write_bytes(b"x")
        os.utime(p, (0, 0))
    return paths


def test_health_sweep_prunes_old_npy_and_legacy_npz_traces(world):
    d, spool, hook, _ = world
    cur, bits, legacy, channels = _old_traces(spool)
    d.health_sweep()
    assert not cur.exists() and not bits.exists() and not legacy.exists()
    assert channels.exists()


def test_retention_zero_keeps_traces(world):
    d, spool, hook, _ = world
    d.cfg = dataclasses.replace(d.cfg, trace_retention_days=0)
    paths = _old_traces(spool)
    d.health_sweep()
    assert all(p.exists() for p in paths)


def test_run_logs_its_version_at_startup(world, caplog):
    import rig
    d, spool, hook, tmp = world
    d._stop = True                          # run() logs "up", then leaves the loop at once
    with caplog.at_level(logging.INFO, logger="rigd-test"):
        d.run()
    assert f"rigd v{rig.__version__} up: 2 rigs" in caplog.text
