import logging
import pathlib

import pytest

from rig import run as RUN
from rig.fake import FakeBackend
from rig.registry import RigEntry, parse_registry
from rig.results import read_energy_csv

ENTRY = RigEntry("rig-f", "rp2350", "P", "K", 1,
                 {"d0": "GP2", "d1": "GP3", "d2": "GP4", "d3": "GP5"}, backend="fake")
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
repeats = 3
timeout_s = 60
seconds_per_repeat = 0.35
'''


@pytest.fixture(autouse=True)
def fast(monkeypatch, tmp_path):
    monkeypatch.setattr(RUN, "SETTLE_S", 0.0)
    monkeypatch.setattr(RUN, "BANNER_S", 0.0)
    monkeypatch.setattr(RUN, "WARMUP_S", 0.2)
    monkeypatch.setenv("RIG_FAKE_MODE", "ok")
    monkeypatch.setenv("RIG_FAKE_OFF_LOG", str(tmp_path / "off.log"))


@pytest.fixture
def job(tmp_path):
    d = tmp_path / "job"
    d.mkdir()
    (d / "manifest.toml").write_text(MANIFEST)
    (d / "fw.elf").write_bytes(b"\x7fELF")
    (d / "job.toml").write_text('job_id = "j1"\nsubmitter = "leo"\n')
    return d


def test_run_job_writes_results(job):
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    res = job / "results"
    rows = read_energy_csv(res / "energy.csv")
    reps = {r["repeat"] for r in rows}
    assert reps == {0, 1, 2, "agg"}
    assert (res / "uart.csv").exists() and (res / "trace_2.npz").exists()
    meta = (res / "meta.toml").read_text()
    assert 'chip = "rp2350"' in meta and "wiring = 1" in meta and 'rig_id = "rig-f"' in meta
    assert 'backend = "fake"' in meta and "sample_rate_hz = 100000" in meta


def test_run_job_turns_output_off_on_success(job, tmp_path):
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    assert "off rig-f" in (tmp_path / "off.log").read_text()


@pytest.mark.parametrize("mode,msg,opened", [
    ("wrong-chip", "rp2040", True),
    ("no-d0", "logic-port VCC", True),
    ("spec-mismatch", "steps_per_window", True),
    ("unhealthy", "unhealthy", False),      # preflight fails before the meter opens
])
def test_run_job_failure_paths(job, tmp_path, monkeypatch, mode, msg, opened):
    monkeypatch.setenv("RIG_FAKE_MODE", mode)
    with pytest.raises(RUN.RunError, match=msg):
        RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    off = tmp_path / "off.log"
    assert (off.exists() and "off rig-f" in off.read_text()) == opened


def test_manifest_pinned_to_other_rig(job):
    (job / "manifest.toml").write_text(MANIFEST.replace('dut = "rp2350"', 'dut = "rp2350"\nrig_id = "rig-x"'))
    with pytest.raises(RUN.RunError, match="rig-x"):
        RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))


def test_main_cli(job, tmp_path, monkeypatch):
    reg = tmp_path / "rigs.toml"
    reg.write_text(REG)
    rc = RUN.main(["--rig", "rig-f", "--registry", str(reg), str(job)])
    assert rc == 0
    assert (job / "results" / "run.log").read_text().count("repeat") >= 3


def test_main_cli_env_and_failure(job, tmp_path, monkeypatch):
    reg = tmp_path / "rigs.toml"
    reg.write_text(REG)
    monkeypatch.setenv("RIG_ID", "rig-f")
    monkeypatch.setenv("RIG_REGISTRY", str(reg))
    monkeypatch.setenv("RIG_FAKE_MODE", "wrong-chip")
    assert RUN.main([str(job)]) == 1
    assert "rp2040" in (job / "results" / "run.log").read_text()


def test_main_unknown_rig(job, tmp_path):
    reg = tmp_path / "rigs.toml"; reg.write_text(REG)
    assert RUN.main(["--rig", "nope", "--registry", str(reg), str(job)]) == 1
