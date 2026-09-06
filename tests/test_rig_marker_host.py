"""Compiles the library with the host backend and checks the record format.
Needs a C compiler; skipped where none is on PATH."""
import pathlib
import shutil
import subprocess

import pytest

from rig.uart import parse_banner, parse_wins

LIB = pathlib.Path(__file__).resolve().parent.parent / "firmware" / "rig_marker"
PROGRAM = r'''
#include <math.h>
#include "rig_marker.h"
int main(void) {
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "host_test"; cfg.config_id = "cfg_x";
    cfg.steps_per_window = 2; cfg.batch = 3;
    cfg.extra_spec = "forward_us=1,idle_ms=2";
    rig_init(&cfg);
    for (int w = 0; w < 2; w++) {
        rig_set_epoch(7, 40 + w);
        rig_window_begin();
        for (int s = 0; s < 2; s++) {
            for (int b = 0; b < 3; b++) {
                rig_phase_begin(RIG_FORWARD);  rig_phase_end(RIG_FORWARD);
                rig_phase_begin(RIG_BACKWARD); rig_phase_end(RIG_BACKWARD);
            }
            rig_phase_begin(RIG_OPTIM); rig_phase_end(RIG_OPTIM);
        }
        rig_window_end(w == 0 ? 1.5f : NAN);
    }
    return 0;
}
'''


@pytest.fixture(scope="module")
def output(tmp_path_factory):
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc:
        pytest.skip("no C compiler")
    d = tmp_path_factory.mktemp("rig_marker")
    (d / "main.c").write_text(PROGRAM)
    subprocess.run([cc, "-std=c11", "-Wall", "-Wextra", "-Werror", f"-I{LIB}",
                    str(d / "main.c"), str(LIB / "rig_marker.c"), str(LIB / "rig_hw_host.c"),
                    "-o", str(d / "t"), "-lm"], check=True)
    # bytes, not text=True: universal newlines would turn \r\n into \n
    return subprocess.run([str(d / "t")], capture_output=True, check=True).stdout.decode()


def test_boot_and_spec_lines(output):
    lines = output.splitlines()
    assert lines[0].startswith("boot,host_test,chip=host,sys_clk_khz=") and "dwt_cyccnt=no" in lines[0]
    assert lines[1] == ("spec,steps_per_window=2,batch=3,config=cfg_x,forward_us=1,idle_ms=2,"
                        "markers=D0:window|D1:forward|D2:backward|D3:optim")
    spec = parse_banner(lines)
    assert spec.batch == 3 and spec.config == "cfg_x" and spec.markers["optim"] == 3


def test_win_lines(output):
    wins = parse_wins(output.splitlines())
    assert [w.nr for w in wins] == [0, 1] and all(w.steps == 2 for w in wins)
    assert wins[0].extra["epoch"] == "7" and wins[0].extra["step"] == "40"
    assert wins[1].extra["step"] == "41"
    assert wins[0].loss == 1.5 and wins[1].extra["loss"] == "nan"
    for w in wins:
        assert w.cyc == 0 and w.cycles("fwd_cyc") == 0 and w.cycles("opt_cyc") == 0
        assert w.us >= 0


def test_lines_end_with_crlf(output):
    assert output.count("\r\n") == 4 and not output.startswith("\r\n")
