import pytest

from rig.profiles.train_steps.records import (PHASE_CYC_KEYS, TrainSpec, WinLine,  # noqa: F401
                                              expected_occurrences, parse_wins, phase_cycles)
from rig.uart import SpecError, parse_banner

BOOT = "boot,rig_selftest,chip=rp2350,work=float32,sys_clk_khz=150000,dwt_cyccnt=yes"
SPEC = ("spec,steps_per_window=10,forward_us=2000,backward_us=2500,optim_us=500,"
        "idle_ms=50,markers=D0:window|D1:forward|D2:backward|D3:optim")


def test_trainspec_requires_window_marker():
    with pytest.raises(SpecError, match="window"):
        TrainSpec.of(parse_banner([BOOT, SPEC.replace("D0:window", "D0:frame")]))


def test_trainspec_requires_steps_per_window():
    with pytest.raises(SpecError, match="steps_per_window"):
        TrainSpec.of(parse_banner([BOOT, "spec,chan=D0:window"]))


def test_trainspec_fields():
    t = TrainSpec.of(parse_banner([BOOT, SPEC]))
    assert t.steps_per_window == 10 and t.batch == 1
    assert t.markers == {"window": 0, "forward": 1, "backward": 2, "optim": 3}
    assert t.phase_us == {"forward": 2000, "backward": 2500, "optim": 500}
    assert t.idle_ms == 50 and t.window_ms() == 100.0


def test_parse_wins():
    wins = parse_wins(["boot,x,chip=rp2350,sys_clk_khz=1,dwt_cyccnt=no",
                       "win,13,10,50038,7505710", "win,bad", "win,14,10,50039,7505711"])
    assert [(w.nr, w.steps, w.us, w.cyc) for w in wins] == [
        (13, 10, 50038, 7505710), (14, 10, 50039, 7505711)]


def test_trainspec_window_ms():
    s = TrainSpec(4, 1, {"window": 0}, {"a": 1000}, 10)
    assert s.window_ms() == 14.0



SPEC2 = ("spec,steps_per_window=10,batch=8,config=har_float32,"
         "markers=D0:window|D1:forward|D2:backward|D3:optim")
WIN2 = ("win,7,10,412345,61851750,fwd_cyc=24000000,bwd_cyc=32000000,"
        "opt_cyc=1500000,epoch=2,step=27,loss=1.2345")


def test_parse_banner_config_and_batch():
    spec = parse_banner([BOOT, SPEC2])
    t = TrainSpec.of(spec)
    assert spec.config == "har_float32" and t.batch == 8
    assert t.phase_us == {} and t.idle_ms == 0


def test_parse_banner_defaults_without_config_and_batch():
    spec = parse_banner([BOOT, SPEC])
    assert spec.config is None and TrainSpec.of(spec).batch == 1


def test_parse_wins_keeps_positional_and_collects_extras():
    w = parse_wins([WIN2, "win,8,10,412300,61845000"])
    assert (w[0].nr, w[0].steps, w[0].us, w[0].cyc) == (7, 10, 412345, 61851750)
    assert w[0].extra["fwd_cyc"] == "24000000" and w[0].loss == 1.2345
    assert w[0].cycles("bwd_cyc") == 32000000 and w[0].cycles("opt_cyc") == 1500000
    assert w[1].extra == {} and w[1].loss is None and w[1].cycles("fwd_cyc") is None
    assert parse_wins(["win,9,10,1,1,loss=nan"])[0].loss is None


def test_win_acc_is_hits_over_n_in_unit_range_and_never_raises():
    """The contract (INTERFACE-419 §3) is acc=<hits>/<n>, nothing else: a bare
    number is what a truncated 'acc=6/8' looks like ('acc=6'), so it is None,
    not 6.0. Out of [0, 1], nan, n=0, garbage, absent: None. Never raises --
    one bad UART line must not abort a run (parse_tolerant's contract)."""
    def acc(field):
        return parse_wins([f"win,1,10,1,1,loss=1.0,{field}"])[0].acc
    assert acc("acc=6/8") == 0.75 and acc("acc=0/8") == 0.0 and acc("acc=8/8") == 1.0
    assert acc("acc=0.75") is None and acc("acc=6") is None
    assert acc("acc=9/8") is None and acc("acc=-1/8") is None and acc("acc=1/2/3") is None
    assert acc("acc=nan") is None and acc("acc=inf") is None and acc("acc=6/0") is None
    assert acc("acc=x/y") is None and acc("acc=") is None and acc("other=1") is None
    assert acc("acc=" + "1" * 400 + "/1") is None          # OverflowError, not a traceback


def test_expected_occurrences():
    assert expected_occurrences("forward", 10, 8) == 80
    assert expected_occurrences("backward", 10, 8) == 80
    assert expected_occurrences("optim", 10, 8) == 10
    assert expected_occurrences("window", 10, 8) == 1
    assert expected_occurrences("other", 10, 8) == 10
    assert expected_occurrences("forward", 10, 1) == 10


def test_phase_cycles_per_occurrence():
    wins = [WinLine(1, 10, 412345, 61851750, {"fwd_cyc": "24000000", "bwd_cyc": "32000000",
                                              "opt_cyc": "1500000"}),
            WinLine(2, 10, 412345, 61851752, {"fwd_cyc": "24000080", "bwd_cyc": "32000000",
                                              "opt_cyc": "1500010"})]
    markers = {"window": 0, "forward": 1, "backward": 2, "optim": 3}
    cyc = phase_cycles(wins, steps=10, batch=8, markers=markers)
    assert cyc["window"] == 61851751.0
    assert cyc["forward"] == (24000000 + 24000080) / 2 / 80
    assert cyc["backward"] == 32000000 / 80 and cyc["optim"] == 1500005 / 10


def test_phase_cycles_without_extras_gives_window_only():
    cyc = phase_cycles([WinLine(1, 10, 50038, 7505710, {})], 10, 1,
                       {"window": 0, "forward": 1})
    assert cyc == {"window": 7505710.0}


def test_trainspec_ignores_channels_that_are_not_its_roles():
    t = TrainSpec.of(parse_banner([BOOT, "spec,steps_per_window=10,"
                                         "chan=D0:window|D1:forward|D4:s4|D6:dataload"]))
    assert t.markers == {"window": 0, "forward": 1}
