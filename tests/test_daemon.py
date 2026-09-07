import dataclasses
import datetime as dt
import logging
import os
import time

import pytest

from rig.config import Config
from rig.daemon import Daemon
from rig.fake import FakeBackend
from rig.registry import parse_registry
from rig.spool import Spool, read_job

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
dut = "rp2350"
[measurement]
n_steps = 10
repeats = 2
timeout_s = {timeout}
seconds_per_repeat = 0.3
'''


class Hook:
    def __init__(self):
        self.events = []

    def fire(self, event, rig, text, key=None):
        self.events.append((event, rig, text, key))
        return True


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    monkeypatch.setenv("RIG_FAKE_OFF_LOG", str(tmp_path / "off.log"))
    # make the child fast: rig-run reads these to shorten fixed waits
    monkeypatch.setenv("RIG_RUN_FAST", "1")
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


def submit(spool, name="b", timeout=60, dut="rp2350", now=None):
    b = spool.staging / "leo" / name
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(MANIFEST.format(timeout=timeout).replace("rp2350", dut))
    (b / "fw.elf").write_bytes(b"\x7fELF")
    return spool.submit(b, "leo", now)      # now: FIFO order is the job id, second by second


def run_until(d, pred, timeout=20.0):
    t_end = time.monotonic() + timeout
    while time.monotonic() < t_end:
        d.tick()
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_claim_run_done(world):
    d, spool, hook, _ = world
    jid = submit(spool)
    d.tick()
    assert spool.find(jid).state == "running" and "rig-f" in d.running
    assert run_until(d, lambda: spool.find(jid).state == "done")
    assert (spool.done / jid / "results" / "energy.csv").exists()
    assert read_job(spool.done / jid)["wiring"] == 4
    assert d.running == {}


def test_two_rigs_run_in_parallel(world):
    d, spool, hook, _ = world
    a = submit(spool, "a", dut="rp2350")
    b = submit(spool, "b", dut="rp2040")
    d.tick()
    assert {r.job_id for r in d.running.values()} == {a, b}


def test_dut_matching_leaves_job_queued(world):
    d, spool, hook, _ = world
    j = submit(spool, "n", dut="nrf52")
    d.tick()
    assert spool.find(j).state == "queued"


def test_watchdog_kills_and_turns_off(world, monkeypatch):
    d, spool, hook, tmp = world
    monkeypatch.setenv("RIG_FAKE_MODE", "hang")
    jid = submit(spool, timeout=1)
    d.tick()
    assert run_until(d, lambda: spool.find(jid).state == "failed", timeout=10)
    assert "timeout" in (spool.failed / jid / "error.txt").read_text()
    assert "off rig-f" in (tmp / "off.log").read_text()


def test_cancel_request_kills(world, monkeypatch):
    d, spool, hook, tmp = world
    monkeypatch.setenv("RIG_FAKE_MODE", "hang")
    jid = submit(spool, timeout=600)
    d.tick()
    spool.request_cancel(jid, "leo asked")
    assert run_until(d, lambda: spool.find(jid).state == "failed", timeout=10)
    assert "leo asked" in (spool.failed / jid / "error.txt").read_text()


def test_unhealthy_rig_notifies_once_and_keeps_job_queued(world, monkeypatch):
    d, spool, hook, _ = world
    monkeypatch.setenv("RIG_FAKE_MODE", "unhealthy")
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
    monkeypatch.setenv("RIG_FAKE_MODE", "wrong-chip")
    a = submit(spool, "a"); b = submit(spool, "b")
    assert run_until(d, lambda: spool.find(a).state == "failed" and spool.find(b).state == "failed")
    assert any(e[0] == "failures" and e[1] == "rig-f" for e in hook.events)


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


def test_shutdown_kills_children(world, monkeypatch):
    d, spool, hook, _ = world
    monkeypatch.setenv("RIG_FAKE_MODE", "hang")
    jid = submit(spool, timeout=600)
    d.tick()
    proc = d.running["rig-f"].proc
    d.shutdown("test")
    assert proc.poll() is not None
    assert spool.find(jid).state == "failed"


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
    monkeypatch.setenv("RIG_FAKE_MODE", "hang")
    jid = submit(spool, timeout=600)
    d.tick()
    (spool.running / "rig-f" / jid / "job.toml").unlink()
    spool.request_cancel(jid, "leo asked")
    assert run_until(d, lambda: spool.find(jid).state == "failed", timeout=10)
    assert d.running == {}
    assert "leo asked" in (spool.failed / jid / "error.txt").read_text()


def test_finish_error_does_not_wedge_the_rig(world, monkeypatch, caplog):
    d, spool, hook, _ = world
    jid = submit(spool)
    d.tick()
    monkeypatch.setattr(spool, "finish",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("ENOSPC")))
    r = d.running["rig-f"]
    with caplog.at_level(logging.ERROR, logger="rigd-test"):
        d._finish(r, False, "boom")
    assert d.running == {}                      # the rig is free for the next job
    assert "ENOSPC" in caplog.text
    d._kill(r)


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


def test_unclaimable_job_is_failed_and_the_next_one_runs(world):
    """Kimi K0: a corrupt job.toml in the OLDEST queued job blocked the rig forever."""
    d, spool, hook, _ = world
    a = submit(spool, "a", now=dt.datetime(2026, 9, 5, 12, 0, 0))
    b = submit(spool, "b", now=dt.datetime(2026, 9, 5, 12, 0, 1))
    (spool.queue / a / "job.toml").write_text("x = [")
    d.tick()                                    # a is refused ...
    d.tick()                                    # ... and b takes the rig
    assert spool.find(a).state == "failed"
    assert "claim failed" in (spool.failed / a / "error.txt").read_text()
    assert spool.find(b).state == "running" and d.running["rig-f"].job_id == b


def _old_trace(spool, jid_name="old"):
    b = spool.staging / "leo" / jid_name
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(MANIFEST.format(timeout=60))
    (b / "fw.elf").write_bytes(b"\x7fELF")
    jid = spool.submit(b, "leo")
    spool.claim(jid, "rig-f", wiring=1)
    d = spool.finish("rig-f", jid, ok=True)
    (d / "results").mkdir()
    p = d / "results" / "trace_0.npz"
    p.write_bytes(b"x")
    os.utime(p, (0, 0))
    return p


def test_health_sweep_prunes_old_traces(world):
    d, spool, hook, _ = world
    p = _old_trace(spool)
    d.health_sweep()
    assert not p.exists()


def test_retention_zero_keeps_traces(world):
    d, spool, hook, _ = world
    d.cfg = dataclasses.replace(d.cfg, trace_retention_days=0)
    p = _old_trace(spool)
    d.health_sweep()
    assert p.exists()


def test_run_logs_its_version_at_startup(world, caplog):
    import rig
    d, spool, hook, tmp = world
    d._stop = True                          # run() logs "up", then leaves the loop at once
    with caplog.at_level(logging.INFO, logger="rigd-test"):
        d.run()
    assert f"rigd v{rig.__version__} up: 2 rigs" in caplog.text
