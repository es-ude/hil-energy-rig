import datetime as dt
import errno
import os
import pathlib
import shutil
import stat

import pytest

from rig.spool import MEASURING_MARKER, TRACE_GLOBS, Spool, SpoolError, make_job_id, read_job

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

NOW = dt.datetime(2026, 9, 2, 14, 15, 3)


def make_bundle(root: pathlib.Path, name="b1") -> pathlib.Path:
    b = root / "staging" / "leo" / name
    b.mkdir(parents=True)
    (b / "manifest.toml").write_text(MANIFEST)
    (b / "fw.elf").write_bytes(b"\x7fELF")
    os.chmod(b / "fw.elf", 0o600)
    return b


@pytest.fixture
def spool(tmp_path):
    s = Spool(tmp_path)
    s.ensure_layout()
    return s


def test_job_id_format():
    jid = make_job_id("leo", NOW, rand="a3f1")
    assert jid == "20260902-141503-leo-a3f1"
    auto = make_job_id("leo", NOW)
    assert auto.startswith("20260902-141503-leo-") and len(auto.rsplit("-", 1)[1]) == 4


def test_submit_moves_bundle_and_writes_job_toml(spool):
    b = make_bundle(spool.root)
    jid = spool.submit(b, "leo", NOW)
    assert not b.exists()
    job_dir = spool.queue / jid
    assert (job_dir / "fw.elf").is_file()
    job = read_job(job_dir)
    assert job["job_id"] == jid and job["submitter"] == "leo"
    assert job["submitted"].startswith("2026-09-02T14:15:03")
    assert "rig_id" not in job
    # g+rwX enforced on the bundle
    assert stat.S_IMODE(os.stat(job_dir / "fw.elf").st_mode) & 0o060 == 0o060
    assert stat.S_IMODE(os.stat(job_dir).st_mode) & 0o070 == 0o070
    # group follows the queue directory (rigusers in production)
    assert os.stat(job_dir / "fw.elf").st_gid == os.stat(spool.queue).st_gid


def test_queued_is_fifo(spool):
    b2 = make_bundle(spool.root, "b2")
    b1 = make_bundle(spool.root, "b1")
    j2 = spool.submit(b2, "leo", NOW + dt.timedelta(seconds=5))
    j1 = spool.submit(b1, "leo", NOW)
    assert [j.job_id for j in spool.queued()] == [j1, j2]
    assert spool.queued()[0].state == "queued"
    assert spool.queued()[0].job["submitter"] == "leo"


def test_claim_then_finish_done(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=2)
    assert run_dir == spool.running / "rig-a" / jid and run_dir.is_dir()
    assert spool.queued() == []
    job = read_job(run_dir)
    assert job["rig_id"] == "rig-a" and job["wiring"] == 2 and "started" in job
    assert job["rigd_version"]
    info = spool.find(jid)
    assert info.state == "running" and info.rig_id == "rig-a"
    done_dir = spool.finish("rig-a", jid, ok=True)
    assert done_dir == spool.done / jid and done_dir.is_dir()
    assert "finished" in read_job(done_dir)
    assert spool.find(jid).state == "done"


def test_finish_failed_writes_error(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    spool.claim(jid, "rig-a", wiring=1)
    d = spool.finish("rig-a", jid, ok=False, error="watchdog: timeout")
    assert d == spool.failed / jid
    assert (d / "error.txt").read_text() == "watchdog: timeout\n"


@pytest.mark.parametrize("ok", [True, False])
def test_finish_removes_the_measuring_marker(spool, ok):
    """results/.measuring only feeds the watchdog while rig-run lives; finish
    removes it so it never reaches done/ or failed/, also when a killed rig-run
    left it behind (#29)."""
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=1)
    (run_dir / "results").mkdir()
    (run_dir / MEASURING_MARKER).write_text("t_mono = 1.0\n")
    (run_dir / "results" / "meta.toml").write_text('end_reason = "incomplete"\n')
    d = spool.finish("rig-a", jid, ok=ok, error=None if ok else "watchdog")
    assert d == (spool.done if ok else spool.failed) / jid
    assert not (d / MEASURING_MARKER).exists()
    assert (d / "results" / "meta.toml").is_file()          # everything else stays


def test_finish_removes_a_symlinked_marker_not_its_target(spool, tmp_path):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=1)
    (run_dir / "results").mkdir()
    target = tmp_path / "outside.txt"
    target.write_text("keep me\n")
    (run_dir / MEASURING_MARKER).symlink_to(target)
    d = spool.finish("rig-a", jid, ok=True)
    assert not os.path.lexists(d / MEASURING_MARKER)
    assert target.read_text() == "keep me\n"


def test_claim_unknown_or_double(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    spool.claim(jid, "rig-a", wiring=1)
    with pytest.raises(SpoolError):
        spool.claim(jid, "rig-b", wiring=1)
    with pytest.raises(SpoolError):
        spool.claim("nope", "rig-a", wiring=1)


def test_cancel_queued(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    d = spool.cancel_queued(jid, "canceled by leo")
    assert d == spool.failed / jid
    assert "canceled by leo" in (d / "error.txt").read_text()
    with pytest.raises(SpoolError):
        spool.cancel_queued(jid, "again")


def test_cancel_request_for_running(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=1)
    assert spool.cancel_requested(run_dir) is None
    spool.request_cancel(jid, "leo asked")
    assert spool.cancel_requested(run_dir) == "leo asked"


def test_running_jobs_and_finished_order(spool):
    a = spool.submit(make_bundle(spool.root, "a"), "leo", NOW)
    b = spool.submit(make_bundle(spool.root, "b"), "leo", NOW + dt.timedelta(seconds=1))
    spool.claim(a, "rig-a", wiring=1)
    spool.claim(b, "rig-b", wiring=1)
    assert {j.rig_id for j in spool.running_jobs()} == {"rig-a", "rig-b"}
    spool.finish("rig-a", a, ok=True)
    spool.finish("rig-b", b, ok=False, error="x")
    fin = spool.finished()
    assert [j.job_id for j in fin] == [b, a]
    assert [j.state for j in fin] == ["failed", "done"]


def test_submit_refuses_bundle_without_manifest(spool):
    b = spool.staging / "leo" / "bad"
    b.mkdir(parents=True)
    with pytest.raises(SpoolError, match="manifest"):
        spool.submit(b, "leo", NOW)


def test_cancel_queued_race_condition(spool, monkeypatch):
    """Test that cancel_queued raises SpoolError when job is claimed during cancellation."""
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    # Monkeypatch os.rename to simulate the job being claimed (removed)
    # This tests that FileNotFoundError is caught and converted to SpoolError
    original_rename = os.rename
    def failing_rename(src, dst):
        raise FileNotFoundError(f"No such directory: {src}")
    monkeypatch.setattr(os, "rename", failing_rename)
    with pytest.raises(SpoolError, match="was claimed while canceling"):
        spool.cancel_queued(jid, "test cancel")


# -- submitter names are attacker-controlled (C1) ---------------------------

@pytest.mark.parametrize("bad", ["pwn}; puts HACKED; {", "a/../b", "", "-x", "Leo",
                                 "a" * 33, "root;rm"])
def test_make_job_id_rejects_hostile_submitter(bad):
    with pytest.raises(SpoolError, match="invalid submitter name"):
        make_job_id(bad, NOW)


def test_submit_rejects_traversing_submitter(spool):
    b = make_bundle(spool.root)
    with pytest.raises(SpoolError, match="invalid submitter name"):
        spool.submit(b, "a/../b", NOW)
    assert not (b / "job.toml").exists()      # bundle untouched


# -- I2: finish must never wedge the rig ------------------------------------

def test_finish_without_job_toml_still_moves_the_job(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=1)
    (run_dir / "job.toml").unlink()
    dst = spool.finish("rig-a", jid, ok=False, error="rig-run exit 3")
    assert dst == spool.failed / jid and spool.find(jid).state == "failed"
    err = (spool.failed / jid / "error.txt").read_text()
    assert "rig-run exit 3" in err and "job.toml" in err


def test_finish_without_job_toml_of_a_good_run_lands_in_done(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=1)
    (run_dir / "job.toml").unlink()
    assert spool.finish("rig-a", jid, ok=True) == spool.done / jid
    assert "job.toml" in (spool.done / jid / "error.txt").read_text()


# -- K0: an unreadable job.toml must not block the queue head ---------------

def test_claim_maps_unreadable_job_toml_to_spool_error(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    (spool.queue / jid / "job.toml").write_text("x = [")
    with pytest.raises(SpoolError, match="unreadable job.toml"):
        spool.claim(jid, "rig-a", wiring=1)
    assert spool.find(jid).state == "queued"


# -- I3: a failed submit rename must not poison the bundle ------------------

def test_submit_rename_across_filesystems_cleans_up(spool, monkeypatch):
    b = make_bundle(spool.root)

    def exdev(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "rename", exdev)
    with pytest.raises(SpoolError, match="same filesystem"):
        spool.submit(b, "leo", NOW)
    assert b.is_dir() and not (b / "job.toml").exists()   # retry stays possible


def test_submit_rename_failure_reports_and_cleans_up(spool, monkeypatch):
    b = make_bundle(spool.root)

    def eacces(src, dst):
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(os, "rename", eacces)
    with pytest.raises(SpoolError, match="Permission denied"):
        spool.submit(b, "leo", NOW)
    assert not (b / "job.toml").exists()


# -- retention: raw traces are the only thing that grows ----------------------

TRACES = ("trace_current_uA.npy", "trace_bits.npy", "trace_0.npz")   # .npz: results before 0.5.0
KEPT = {"channels.csv", "meta.toml", "uart.csv", "run.log"}


def _traces(d):
    return sorted(f.name for f in (d / "results").iterdir() if f.name.startswith("trace_"))


def test_trace_globs_cover_npy_and_legacy_npz():
    assert TRACE_GLOBS == ("results/trace_*.npy", "results/trace_*.npz")


def _finished_job(spool, name, state, age_s):
    jid = spool.submit(make_bundle(spool.root, name), "leo",
                       NOW + dt.timedelta(seconds=len(name)))
    spool.claim(jid, "rig-a", wiring=1)
    d = spool.finish("rig-a", jid, ok=(state == "done"), error=None if state == "done" else "x")
    res = d / "results"
    res.mkdir()
    for f in (*TRACES, *KEPT):
        (res / f).write_bytes(b"x")
    old = 1_700_000_000.0 - age_s
    for f in res.iterdir():
        os.utime(f, (old, old))
    return d


def test_prune_traces_deletes_only_old_raw_traces(spool):
    old_done = _finished_job(spool, "a", "done", age_s=40 * 86400)
    old_failed = _finished_job(spool, "bb", "failed", age_s=40 * 86400)
    fresh = _finished_job(spool, "ccc", "done", age_s=1 * 86400)
    n = spool.prune_traces(max_age_s=30 * 86400, now=1_700_000_000.0)
    assert n == 2 * len(TRACES)
    for d in (old_done, old_failed):
        assert _traces(d) == []
        assert {f.name for f in (d / "results").iterdir()} == KEPT
    assert _traces(fresh) == sorted(TRACES)
    assert spool.prune_traces(max_age_s=30 * 86400, now=1_700_000_000.0) == 0


def test_prune_traces_ignores_running_and_queued(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=1)
    (run_dir / "results").mkdir()
    for f in TRACES:
        (run_dir / "results" / f).write_bytes(b"x")
        os.utime(run_dir / "results" / f, (0, 0))
    assert spool.prune_traces(max_age_s=1, now=1_700_000_000.0) == 0
    assert _traces(run_dir) == sorted(TRACES)


# -- results/.measuring: watchdog stage 2 (spec §5.4) ----------------------------

# what rig-run writes (Task 7); rigd reads the mtime only, never this content
MARKER_TEXT = 't_mono = 12345.678\nt_wall = "2026-10-09T10:00:01.234"\nmax_duration_s = 100\n'


def test_measuring_age_from_marker_mtime(spool):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=1)
    assert spool.measuring_age(run_dir) is None            # no results/ yet
    (run_dir / "results").mkdir()
    assert spool.measuring_age(run_dir) is None            # results/, no marker
    marker = run_dir / MEASURING_MARKER
    marker.write_text(MARKER_TEXT)
    os.utime(marker, (1_700_000_000.0, 1_700_000_000.0))
    assert spool.measuring_age(run_dir, now=1_700_000_012.5) == 12.5


def test_measuring_age_ignores_a_symlink_or_directory(spool, tmp_path):
    jid = spool.submit(make_bundle(spool.root), "leo", NOW)
    run_dir = spool.claim(jid, "rig-a", wiring=1)
    (run_dir / "results").mkdir()
    target = tmp_path / "elsewhere"
    target.write_text(MARKER_TEXT)
    (run_dir / MEASURING_MARKER).symlink_to(target)
    assert spool.measuring_age(run_dir) is None
    (run_dir / MEASURING_MARKER).unlink()
    (run_dir / MEASURING_MARKER).mkdir()
    assert spool.measuring_age(run_dir) is None
