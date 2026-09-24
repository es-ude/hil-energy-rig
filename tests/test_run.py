import logging
import pathlib
import tomllib

import pytest

from rig import run as RUN
from rig.analyze import main as analyze_main
from rig.channels import read_channels_csv
from rig.devices import DeviceNotFound
from rig.profiles import ProfileError
from rig.fake import FakeBackend
from rig.registry import RigEntry, parse_registry
from rig.profiles.train_steps.energy import read_energy_csv

ENTRY = RigEntry("rig-f", "rp2350", "P", "K", 1,
                 {f"d{n}": f"GP{n + 2}" for n in range(8)}, backend="fake")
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
    assert "repeats = 3" in meta and "n_steps = 10" in meta and "timeout_s = 60" in meta
    assert '[logic_map]' in meta and 'd0 = "GP2"' in meta


def test_run_job_turns_output_off_on_success(job, tmp_path):
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    assert "off rig-f" in (tmp_path / "off.log").read_text()


@pytest.mark.parametrize("mode,msg,opened", [
    ("wrong-chip", "rp2040", True),
    ("no-d0", r"logic-port VCC.*longer than one repeat", True),
    ("spec-mismatch", "steps_per_window", True),
    ("config-mismatch", "config", True),
    ("unhealthy", "unhealthy", False),      # preflight fails before the meter opens
])
def test_run_job_failure_paths(job, tmp_path, monkeypatch, mode, msg, opened):
    monkeypatch.setenv("RIG_FAKE_MODE", mode)
    with pytest.raises((RUN.RunError, ProfileError), match=msg):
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


def test_main_logs_bare_runtime_error(job, tmp_path, monkeypatch):
    """Ppk2Rig.open() and SerialUart.stop() raise plain RuntimeError -- those must
    land in run.log with rc=1, not as a traceback past main()."""
    reg = tmp_path / "rigs.toml"
    reg.write_text(REG)

    def boom(*a, **kw):
        raise RuntimeError("UART reader failed: unplugged")

    monkeypatch.setattr(RUN, "run_job", boom)
    assert RUN.main(["--rig", "rig-f", "--registry", str(reg), str(job)]) == 1
    assert "unplugged" in (job / "results" / "run.log").read_text()


def test_main_device_not_found_keeps_rc3(job, tmp_path, monkeypatch):
    """DeviceNotFound is itself a RuntimeError: its clause must stay above the
    broad one, or a missing probe would report rc=1 instead of rc=3."""
    reg = tmp_path / "rigs.toml"
    reg.write_text(REG)

    def boom(*a, **kw):
        raise DeviceNotFound("no probe with serial P")

    monkeypatch.setattr(RUN, "run_job", boom)
    assert RUN.main(["--rig", "rig-f", "--registry", str(reg), str(job)]) == 3


def test_main_corrupt_job_toml_still_runs(job, tmp_path):
    """job.toml is submitter-written; a broken one costs the job_id, not the run."""
    (job / "job.toml").write_text("job_id = [unclosed\n")
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    assert "job_id" not in (job / "results" / "meta.toml").read_text()


def test_file_logger_does_not_propagate(job):
    log = RUN._setup_log(job)
    assert log.propagate is False


def test_main_unknown_rig(job, tmp_path):
    reg = tmp_path / "rigs.toml"; reg.write_text(REG)
    assert RUN.main(["--rig", "nope", "--registry", str(reg), str(job)]) == 1


def test_meta_records_config_batch_and_cycles(job):
    """The fake firmware echoes the manifest's config_id ("c" in MANIFEST),
    reports batch=1 and per-phase cycles at 150 MHz: they must land in
    meta.toml and energy.csv."""
    import tomllib
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    meta = tomllib.loads((job / "results" / "meta.toml").read_text())
    assert meta["config"] == "c" and meta["batch"] == 1
    assert len(meta["loss_first"]) == 3 and meta["loss_last"][0] < meta["loss_first"][0]
    assert len(meta["acc_first"]) == 3 and meta["acc_last"][0] > meta["acc_first"][0]
    assert all(0.0 <= a <= 1.0 for a in meta["acc_first"] + meta["acc_last"])


def test_meta_without_acc_when_the_firmware_sends_none(job, monkeypatch):
    """The selftest firmware reports loss=nan and no acc: neither key in meta.toml."""
    import tomllib
    monkeypatch.setenv("RIG_FAKE_MODE", "no-acc")
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    meta = tomllib.loads((job / "results" / "meta.toml").read_text())
    assert "acc_first" not in meta and "acc_last" not in meta and "loss_first" in meta
    rows = read_energy_csv(job / "results" / "energy.csv")
    fwd = next(r for r in rows if r["repeat"] == "agg" and r["phase"] == "forward")
    assert fwd["cyc"] == pytest.approx(2000 * 150, rel=1e-6)     # 2000 us at 150 MHz


def test_batch_zero_is_rejected(job):
    """batch divides the per-phase occurrence counts (phase_cycles) and drives
    the expected counts in rigctl check: 0 must not reach either."""
    from rig.profiles import train_steps
    from rig.uart import FirmwareSpec
    spec = FirmwareSpec(name="fw", chip="rp2350", sys_clk_khz=150000, dwt_cyccnt=True,
                        channels={0: "window"}, fields={"steps_per_window": "10", "batch": "0"},
                        config="c")
    with pytest.raises(ProfileError, match="batch"):
        train_steps.validate(spec, RUN.load_manifest(job))


def test_no_dwt_leaves_cycles_empty(job, monkeypatch):
    """dwt_cyccnt=no in the boot line (RP2040): zeros from the firmware must
    not become 'cyc' values that rigctl check would then reject."""
    import rig.fake as F
    orig = F._State.banner
    monkeypatch.setattr(F._State, "banner",
                        lambda self: [l.replace("dwt_cyccnt=yes", "dwt_cyccnt=no") for l in orig(self)])
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    rows = read_energy_csv(job / "results" / "energy.csv")
    assert all(r["cyc"] == "" for r in rows)


def test_slow_window_survives_the_d0_guard(job, tmp_path, monkeypatch):
    """#18: a window longer than WARMUP_S shows no edge in the first slice; the
    guard keeps listening for up to one repeat instead of blaming the wiring."""
    monkeypatch.setenv("RIG_FAKE_MODE", "slow-window")      # D0 silent for 0.5 s
    (job / "manifest.toml").write_text(MANIFEST.replace("seconds_per_repeat = 0.35",
                                                        "seconds_per_repeat = 1.0"))
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    assert (job / "results" / "energy.csv").exists()


def test_d0_guard_names_the_repeat_length(job, tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_FAKE_MODE", "no-d0")
    with pytest.raises(RUN.RunError, match=r"no edges within 0\.4 s.*longer than one repeat \(0\.35 s\)"):
        RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))


def test_uart_csv_keeps_every_line_with_a_timestamp(job, tmp_path):
    """#21: banner, warm-up and post-run lines are logged too, each stamped."""
    import csv
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    rows = list(csv.DictReader((job / "results" / "uart.csv").open()))
    assert set(rows[0]) == {"repeat", "t", "line"}
    phases = [r["repeat"] for r in rows]
    assert phases[0] == "banner" and rows[0]["line"].startswith("boot,")
    assert rows[1]["line"].startswith("spec,")
    assert "warmup" in phases and phases.index("warmup") < phases.index("0")
    assert any(r["repeat"] == "warmup" and r["line"].startswith("win,") for r in rows)
    assert phases[-1] == "tail"
    assert all(len(r["t"]) >= 19 for r in rows)                  # ISO wall clock with ms
    assert [r for r in rows if r["repeat"] == "2"]                # repeats are still numbered


def test_run_writes_channels_csv_and_profile_meta(job):
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    rows = read_channels_csv(job / "results" / "channels.csv")
    reps = {r["repeat"] for r in rows}
    assert reps == {0, 1, 2, "agg"}
    assert sum(1 for r in rows if r["repeat"] == 0) == 9
    meta = tomllib.loads((job / "results" / "meta.toml").read_text())
    assert meta["profile"] == "train_steps" and meta["channels"]["D0"] == "window"


def test_profile_none_writes_no_energy_csv(job):
    m = (job / "manifest.toml").read_text().replace("n_steps = 10\n", "") \
        .replace("[measurement]\n", '[measurement]\nprofile = "none"\n')
    (job / "manifest.toml").write_text(m)
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    assert (job / "results" / "channels.csv").exists()
    assert not (job / "results" / "energy.csv").exists()


def test_rig_analyze_reproduces_energy_csv(job):
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    before = read_energy_csv(job / "results" / "energy.csv")
    (job / "results" / "energy.csv").unlink()
    assert analyze_main([str(job)]) == 0
    after = read_energy_csv(job / "results" / "energy.csv")
    assert [r["phase"] for r in after] == [r["phase"] for r in before]
    for a, b in zip(after, before):
        if b["e_uJ"] != "":
            assert a["e_uJ"] == pytest.approx(b["e_uJ"], rel=1e-6)


def test_fake_signature_passes_the_selftest_channel_check(job):
    """synth's D4..D7 signature through the real core: channels.csv from a
    run_job satisfies check_channels, and names s4..s7 reach meta.toml."""
    from rig.selftest import check_channels
    m = (job / "manifest.toml").read_text().replace("seconds_per_repeat = 0.35",
                                                    "seconds_per_repeat = 0.6")
    (job / "manifest.toml").write_text(m)
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    rows = read_channels_csv(job / "results" / "channels.csv")
    assert check_channels(rows) == []
    meta = tomllib.loads((job / "results" / "meta.toml").read_text())
    assert meta["channels"]["D7"] == "s7" and meta["markers"] == {
        "window": "D0", "forward": "D1", "backward": "D2", "optim": "D3"}


def test_rig_analyze_unknown_profile_and_broken_trace(job, capsys):
    RUN.run_job(ENTRY, job, FakeBackend(), logging.getLogger("t"))
    assert analyze_main([str(job), "--profile", "nope"]) == 2
    assert "unknown profile 'nope'" in capsys.readouterr().err
    import numpy as np
    np.savez(job / "results" / "trace_1.npz", bits=np.zeros(3, np.uint8))   # no current_uA
    assert analyze_main([str(job)]) == 1
    assert "unknown profile" not in capsys.readouterr().err
