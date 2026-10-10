import tomllib

import pytest

from rig.analyze import main
from rig.channels import analyze_trace, read_channels_csv
from tests._results import ALL, span, write_result


def _job(tmp_path, **kw):
    job = tmp_path / "job"
    write_result(job / "results", **kw)
    (job / "results" / "channels.csv").unlink()      # prove it is recomputed
    return job


def _meta(job) -> dict:
    return tomllib.loads((job / "results" / "meta.toml").read_text())


def test_recomputes_channels_csv_and_meta_energy(tmp_path, capsys):
    job = _job(tmp_path, meta={"energy_uJ": 0.0, "i_mean_uA": 0.0})
    assert main([str(job)]) == 0
    assert "channels.csv" in capsys.readouterr().out
    expected = {r["signal"]: r for r in analyze_trace(*span(), ALL)}
    got = {r["signal"]: r for r in read_channels_csv(job / "results" / "channels.csv")}
    assert set(got) == set(expected)
    for name, row in expected.items():
        if name != "total":
            assert got[name]["n_high"] == row["n_high"] and got[name]["edges"] == row["edges"]
    meta = _meta(job)
    assert meta["energy_uJ"] == pytest.approx(float(expected["total"]["e_high_total_uJ"]))
    assert meta["i_mean_uA"] == pytest.approx(float(expected["total"]["i_high_uA"]))
    assert not (job / "results" / "channels.csv.tmp").exists()


def test_driven_set_comes_from_meta(tmp_path):
    job = _job(tmp_path, driven=frozenset({0, 7}))
    assert main([str(job)]) == 0
    got = {r["signal"]: r for r in read_channels_csv(job / "results" / "channels.csv")}
    assert got["signal 0"]["driven"] == "yes" and got["signal 7"]["driven"] == "yes"
    assert got["signal 3"]["driven"] == "no"


def test_incomplete_result_is_reanalysable(tmp_path):
    job = _job(tmp_path, meta={"end_reason": "incomplete", "job_status": "error"})
    assert main([str(job)]) == 0
    assert (job / "results" / "channels.csv").exists()
    meta = _meta(job)
    assert meta["end_reason"] == "incomplete" and meta["job_status"] == "error"


def test_analysis_error_recovers_to_ok(tmp_path, capsys):
    job = _job(tmp_path, meta={"job_status": "analysis_error"})
    assert main([str(job)]) == 0
    assert _meta(job)["job_status"] == "ok"
    assert "analysis_error -> ok" in capsys.readouterr().out


def test_earlier_version_is_refused(tmp_path, capsys):
    res = tmp_path / "job" / "results"
    res.mkdir(parents=True)
    (res / "meta.toml").write_text('profile = "none"\nsys_clk_khz = 150000\n')
    (res / "trace_0.npz").write_bytes(b"")
    assert main([str(tmp_path / "job")]) == 1
    assert "earlier rig version; not re-analysable" in capsys.readouterr().err
    assert not (res / "channels.csv").exists()


def test_missing_meta_or_trace_is_a_message(tmp_path, capsys):
    assert main([str(tmp_path / "nojob")]) == 1
    assert "rig-analyze:" in capsys.readouterr().err
    job = _job(tmp_path)
    (job / "results" / "trace_bits.npy").unlink()
    assert main([str(job)]) == 1
    assert "trace files missing: trace_bits.npy" in capsys.readouterr().err


def test_profile_option_is_gone(tmp_path):
    with pytest.raises(SystemExit) as e:
        main([str(tmp_path), "--profile", "none"])
    assert e.value.code == 2
