import numpy as np
import pytest

from rig import results as R
from rig.capture import CaptureError, load_capture, read_uart_lines

MANIFEST = '''[firmware]
elf = "fw.elf"
git_sha = "a"
config_id = "c"
[rig]
dut = "rp2350"
[measurement]
repeats = 2
timeout_s = 60
profile = "none"
'''
BANNER = ["boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes", "spec,config=c,chan=D4:s4"]


def _job(tmp_path, repeats=2):
    job = tmp_path / "job"; res = job / "results"; res.mkdir(parents=True)
    (job / "manifest.toml").write_text(MANIFEST)
    lines = [("banner", "t", l) for l in BANNER] + [("0", "t", "hello"), ("1", "t", "x,1")]
    R.write_uart_csv(res / "uart.csv", lines)
    for i in range(repeats):
        R.write_trace(res / f"trace_{i}.npz", np.full(10, float(i)), np.zeros(10, np.uint8))
    return job


def test_read_uart_lines_groups_by_label(tmp_path):
    job = _job(tmp_path)
    g = read_uart_lines(job / "results" / "uart.csv")
    assert g["banner"] == BANNER and g["0"] == ["hello"] and g["1"] == ["x,1"]


def test_load_capture_yields_repeats_lazily(tmp_path):
    cap = load_capture(_job(tmp_path))
    assert cap.spec.channels == {4: "s4"} and cap.manifest.profile == "none"
    reps = list(cap.repeats())
    assert [r.index for r in reps] == [0, 1]
    assert reps[1].current_uA[0] == 1.0 and reps[0].uart_lines == ["hello"]


def test_load_capture_refuses_missing_traces(tmp_path):
    job = _job(tmp_path)
    (job / "results" / "trace_1.npz").unlink()
    with pytest.raises(CaptureError, match="trace_1"):
        load_capture(job)


def test_read_uart_lines_skips_empty_and_short_rows(tmp_path):
    p = tmp_path / "uart.csv"
    p.write_text("repeat,t,line\n0,t,a\n0,t,\n1\n0,t,b,extra\n")
    assert read_uart_lines(p) == {"0": ["a", "b"]}
