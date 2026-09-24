"""Compiles the library with the host backend and checks the record format.
Needs a C compiler; skipped where none is on PATH."""
import os
import pathlib
import re
import shutil
import subprocess

import pytest

from rig.profiles.train_steps.records import TrainSpec
from rig.profiles.train_steps.records import parse_wins
from rig.uart import SpecError, parse_banner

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
        if (w == 0) rig_window_end_ex(1.5f, "acc=6/8");
        else        rig_window_end(NAN);
    }
    return 0;
}
'''


# Well past the 256-byte record buffer: truncation must cut inside extra_spec.
LONG_SPEC = ",".join(f"p{i:02d}=123456" for i in range(30))
OVERLONG_PROGRAM = PROGRAM.replace('cfg.extra_spec = "forward_us=1,idle_ms=2";',
                                   f'cfg.extra_spec = "{LONG_SPEC}";')
# A win extra far past the buffer: acc= is the last field and must be cut, not
# half-written ("acc=6" would read as a plausible number to a lenient parser).
LONG_EXTRA = ",".join(f"e{i:02d}=123456" for i in range(20)) + ",acc=61/64"
OVERLONG_WIN_PROGRAM = PROGRAM.replace('rig_window_end_ex(1.5f, "acc=6/8")',
                                       f'rig_window_end_ex(1.5f, "{LONG_EXTRA}")')
# extra_boot set, extra_spec NULL: the other side of both optional-field branches.
BOOT_EXTRA_PROGRAM = r'''
#include <math.h>
#include "rig_marker.h"
int main(void) {
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "boot_test"; cfg.config_id = "cfg_b";
    cfg.extra_boot = "git=deadbeef";
    rig_init(&cfg);
    rig_window_begin();
    rig_phase_begin(RIG_FORWARD); rig_phase_end(RIG_FORWARD);
    rig_window_end_ex(0.25f, "");       /* empty extra: same record as rig_window_end */
    return 0;
}
'''


def build_and_run(d, name, program, env=None):
    """Compile one program against the library and return its raw stdout."""
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc:
        pytest.skip("no C compiler")
    (d / f"{name}.c").write_text(program)
    subprocess.run([cc, "-std=c11", "-Wall", "-Wextra", "-Werror", f"-I{LIB}",
                    str(d / f"{name}.c"), str(LIB / "rig_marker.c"), str(LIB / "rig_hw_host.c"),
                    "-o", str(d / name), "-lm"], check=True)
    # bytes, not text=True: universal newlines would turn \r\n into \n
    return subprocess.run([str(d / name)], capture_output=True, check=True,
                          env=env).stdout.decode()


@pytest.fixture(scope="module")
def output(tmp_path_factory):
    return build_and_run(tmp_path_factory.mktemp("rig_marker"), "main", PROGRAM)


@pytest.fixture(scope="module")
def boot_extra_output(tmp_path_factory):
    return build_and_run(tmp_path_factory.mktemp("rig_boot_extra"), "boot_extra",
                         BOOT_EXTRA_PROGRAM)


@pytest.fixture(scope="module")
def overlong_win_output(tmp_path_factory):
    return build_and_run(tmp_path_factory.mktemp("rig_overlong_win"), "overlong_win",
                         OVERLONG_WIN_PROGRAM)


@pytest.fixture(scope="module")
def overlong_output(tmp_path_factory):
    return build_and_run(tmp_path_factory.mktemp("rig_overlong"), "overlong",
                         OVERLONG_PROGRAM)


def test_boot_and_spec_lines(output):
    lines = output.splitlines()
    assert lines[0].startswith("boot,host_test,chip=host,sys_clk_khz=") and "dwt_cyccnt=no" in lines[0]
    assert lines[1] == ("spec,steps_per_window=2,batch=3,config=cfg_x,"
                        "chan=D0:window|D1:forward|D2:backward|D3:optim,forward_us=1,idle_ms=2")
    spec = parse_banner(lines)
    assert TrainSpec.of(spec).batch == 3 and spec.config == "cfg_x" and TrainSpec.of(spec).markers["optim"] == 3


def test_win_lines(output):
    wins = parse_wins(output.splitlines())
    assert [w.nr for w in wins] == [0, 1] and all(w.steps == 2 for w in wins)
    assert wins[0].extra["epoch"] == "7" and wins[0].extra["step"] == "40"
    assert wins[1].extra["step"] == "41"
    assert wins[0].loss == 1.5 and wins[1].extra["loss"] == "nan"
    assert output.splitlines()[2].endswith(",loss=1.5,acc=6/8")
    assert wins[0].extra["acc"] == "6/8" and wins[0].acc == 0.75
    assert "acc" not in wins[1].extra and wins[1].acc is None
    for w in wins:
        assert w.cyc == 0 and w.cycles("fwd_cyc") == 0 and w.cycles("opt_cyc") == 0
        assert w.us >= 0


def test_lines_end_with_crlf(output):
    assert output.count("\r\n") == 4 and not output.startswith("\r\n")


def test_extra_boot_without_extra_spec(boot_extra_output):
    """The other branch of both optional fields: boot gets a suffix, spec does not."""
    lines = boot_extra_output.splitlines()
    assert lines[0] == "boot,boot_test,chip=host,sys_clk_khz=0,dwt_cyccnt=no,git=deadbeef"
    assert lines[1] == ("spec,steps_per_window=1,batch=1,config=cfg_b,"
                        "chan=D0:window|D1:forward|D2:backward|D3:optim")
    spec = parse_banner(lines)
    assert spec.config == "cfg_b" and TrainSpec.of(spec).batch == 1 and TrainSpec.of(spec).phase_us == {}
    assert lines[2].endswith(",loss=0.25") and parse_wins(lines)[0].loss == 0.25


def test_overlong_spec_does_not_swallow_the_next_record(overlong_output):
    """A record too long for the buffer must stay a short line: it keeps its
    CRLF, so it cannot merge with -- and hide -- the win line after it."""
    assert overlong_output.count("\r\n") == 4          # boot + spec + 2 win records
    wins = parse_wins(overlong_output.splitlines())
    assert [w.nr for w in wins] == [0, 1]
    assert [w.loss for w in wins] == [1.5, None]
    try:
        ts = TrainSpec.of(parse_banner(overlong_output.splitlines()))
    except SpecError:
        return                                          # truncated banner, loudly rejected
    assert ts.markers == {"window": 0, "forward": 1, "backward": 2, "optim": 3}


def test_overlong_win_extra_is_cut_at_a_field_boundary(overlong_win_output):
    """The truncated win record ends after a COMPLETE key=value field: the host
    must never see 'acc=6' where the firmware wrote 'acc=61/64'."""
    assert overlong_win_output.count("\r\n") == 4
    win = overlong_win_output.splitlines()[2]
    assert win.startswith("win,0,2,") and len(win) < 256
    fields = win.split(",")[5:]                     # after key + 4 positional
    assert all(f.startswith(("fwd_cyc=", "bwd_cyc=", "opt_cyc=", "epoch=", "step=", "loss="))
               or re.fullmatch(r"e\d\d=123456", f) for f in fields), fields
    wins = parse_wins(overlong_win_output.splitlines())
    assert [w.loss for w in wins] == [1.5, None] and wins[0].acc is None


CHAN_PROGRAM = r'''
#include <math.h>
#include "rig_marker.h"
int main(void) {
    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "chan_test"; cfg.config_id = "c";
    cfg.chan_names[4] = "s4"; cfg.chan_names[7] = "s7";
    rig_init(&cfg);
    rig_window_begin();
    rig_chan_put(0x90, 0x90);
    rig_chan_set(4, 0);
    rig_window_end(NAN);
    return 0;
}
'''
BAD_CONFIGS = {
    "dup": 'cfg.chan_names[0] = "x";',              # D0 is the window
    "name": 'cfg.chan_names[5] = "=cmd";',
    "range": "cfg.d_optim = 9;",
    "pin_d0": "cfg.pin_d0 = 23;",
    "dupname": 'cfg.chan_names[6] = "s4";',
    "pin_d0_uart": "cfg.pin_d0 = 1;",
    "long": 'cfg.config_id = "' + "c" * 200 + '";',
}


@pytest.fixture(scope="module")
def chan_output(tmp_path_factory):
    return build_and_run(tmp_path_factory.mktemp("rig_chan"), "chan", CHAN_PROGRAM,
                         env={**os.environ, "RIG_HOST_TRACE": "1"})


def test_spec_line_lists_all_named_channels(chan_output):
    spec = parse_banner(chan_output.splitlines())
    assert spec.channels == {0: "window", 1: "forward", 2: "backward", 3: "optim",
                             4: "s4", 7: "s7"}


def test_every_channel_goes_through_one_masked_write(chan_output):
    ch = [l.split(",")[1:] for l in chan_output.splitlines() if l.startswith("chan,")]
    # window up, D4|D7 up in one write, D4 down, window down
    assert ch == [["01", "01", "01"], ["90", "90", "91"], ["10", "00", "81"], ["01", "00", "80"]]


@pytest.mark.parametrize("bad", sorted(BAD_CONFIGS))
def test_bad_config_emits_err_instead_of_spec_and_drives_no_pin(tmp_path, bad):
    prog = CHAN_PROGRAM.replace("rig_init(&cfg);", BAD_CONFIGS[bad] + " rig_init(&cfg);")
    out = build_and_run(tmp_path, bad, prog, env={**os.environ, "RIG_HOST_TRACE": "1"})
    lines = out.splitlines()
    assert not any(l.startswith("spec,") for l in lines)
    reason = {"dupname": "dup", "pin_d0_uart": "pin_d0"}.get(bad, bad)
    assert f"err,chan,{reason}" in lines
    assert not any(l.startswith("chan,") for l in lines)
    with pytest.raises(SpecError, match="spec"):
        parse_banner(lines)
