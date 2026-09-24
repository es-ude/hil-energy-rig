from rig.profiles.train_steps.check import check_job, read_uart_csv
from rig.profiles.train_steps.records import WinLine

META = {"markers": {"window": "D0", "forward": "D1", "backward": "D2", "optim": "D3"},
        "steps_per_window": 10, "sys_clk_khz": 150000, "batch": 8}


def rows(n_fwd=80, n_bwd=80, n_opt=10, dt=0.004, fwd_cyc=300000.0, e_fwd=124.5, e_win=3098.0):
    out = []
    for rep in (0, 1, "agg"):
        out += [
            {"repeat": rep, "phase": "window", "n": 5, "t_us": 412345.0, "e_uJ": e_win * 8,
             "e_step_uJ": e_win * 8 / 10, "uart_dt_pct": dt, "cyc": 61851750.0},
            {"repeat": rep, "phase": "forward", "n": n_fwd, "t_us": 2000.0, "e_uJ": e_fwd,
             "e_step_uJ": e_fwd, "uart_dt_pct": "", "cyc": fwd_cyc},
            {"repeat": rep, "phase": "backward", "n": n_bwd, "t_us": 2500.0, "e_uJ": 154.1,
             "e_step_uJ": 154.1, "uart_dt_pct": "", "cyc": 375000.0},
            {"repeat": rep, "phase": "optim", "n": n_opt, "t_us": 500.0, "e_uJ": 30.9,
             "e_step_uJ": 30.9, "uart_dt_pct": "", "cyc": 75000.0},
        ]
    return out


def wins(losses=(1.8, 1.5, 1.2)):
    """The DUT trains on across repeats, so repeat 1 sits below repeat 0."""
    return {rep: [WinLine(i, 10, 412345, 61851750, {"loss": str(l - 0.3 * rep)})
                  for i, l in enumerate(losses)] for rep in (0, 1)}


def test_pass():
    assert check_job(rows(), META, wins()) == []


def test_batch_defaults_to_one():
    meta = {k: v for k, v in META.items() if k != "batch"}
    assert check_job(rows(n_fwd=10, n_bwd=10), meta, wins()) == []
    assert any("expected 10" in p for p in check_job(rows(), meta, wins()))


def test_occurrence_count_mismatch():
    assert any("forward: 79 per window, expected 80" in p
               for p in check_job(rows(n_fwd=79), META, wins()))
    assert any("optim: 9 per window, expected 10" in p
               for p in check_job(rows(n_opt=9), META, wins()))


def test_too_few_windows():
    r = rows()
    for x in r:
        if x["phase"] == "window":
            x["n"] = 2
    assert any("windows" in p for p in check_job(r, META, wins()))


def test_uart_deviation():
    assert any("uart" in p.lower() for p in check_job(rows(dt=0.2), META, wins()))


def test_missing_uart_cross_check_is_a_problem():
    """An empty uart_dt_pct means no win lines arrived, so spec §6.3's duration
    check never ran: no evidence is not a pass (unlike missing cyc/loss)."""
    problems = check_job(rows(dt=""), META, wins())
    assert [p for p in problems if "UART" in p] == problems != []
    assert "repeat 0" in problems[0] and "repeat 1" in problems[1]


def test_cycles_disagree_with_marker_duration():
    # 300000 cycles at 150 MHz = 2000 us, matches; 310000 = 2066.7 us, 3.3 % off
    assert check_job(rows(fwd_cyc=300000.0), META, wins()) == []
    assert any("forward" in p and "cycles" in p
               for p in check_job(rows(fwd_cyc=310000.0), META, wins()))


def _cyc_rows(t_us, us_from_cyc):
    """A passing job whose 'optim' phase lasts t_us while its cycle count
    claims us_from_cyc. Only the cycle check looks at either number."""
    r = rows()
    for x in r:
        if x["phase"] == "optim":
            x["t_us"] = t_us
            x["cyc"] = us_from_cyc * META["sys_clk_khz"] / 1000.0
    return r


def test_cycle_tolerance_has_a_floor_of_two_sample_periods():
    # t_us comes from the PPK2 at 100 kHz, so it is quantized to 10 us: on a
    # 500 us phase 0.5 % is 2.5 us, a quarter of a sample. The 20 us floor decides.
    assert check_job(_cyc_rows(500.0, 512.0), META, wins()) == []          # 12 us
    bad = check_job(_cyc_rows(500.0, 525.0), META, wins())                 # 25 us
    assert any("optim" in p and "cycles" in p and "limit 20.0 us" in p for p in bad)
    # A window-long phase is far above the floor, so 0.5 % decides again.
    assert check_job(_cyc_rows(50000.0, 50200.0), META, wins()) == []      # 0.4 %
    assert any("optim" in p and "cycles" in p
               for p in check_job(_cyc_rows(50000.0, 50300.0), META, wins()))  # 0.6 %


def test_missing_or_zero_cycles_are_not_a_problem():
    r = rows()
    for x in r:
        x["cyc"] = ""
    assert check_job(r, META, wins()) == []
    assert check_job(rows(fwd_cyc=0.0), META, wins()) == []     # RP2040: no DWT


def test_loss_must_decrease():
    flat = {rep: wins()[0] for rep in (0, 1)}                   # no progress across repeats
    assert any("loss" in p for p in check_job(rows(), META, flat))
    assert check_job(rows(), META, wins((1.2, 1.9))) == []      # < 3 windows: skipped
    assert check_job(rows(), META, {}) == []                    # no loss reported


def _wins_per_rep(**per_rep):
    return {int(k[1:]): [WinLine(i, 1, 13464, 0, {"loss": str(l)}) for i, l in enumerate(v)]
            for k, v in per_rep.items()}


def test_loss_trend_is_judged_across_the_job_not_per_repeat():
    """At one step per window the window loss is an 8-sample mean and rises as
    often as it falls within a repeat; over the job it must come down."""
    noisy_but_down = _wins_per_rep(r0=(1.7, 1.9, 1.8), r1=(1.5, 1.6, 1.4))
    assert check_job(rows(), META, noisy_but_down) == []
    up = _wins_per_rep(r0=(1.5, 1.4, 1.3), r1=(1.6, 1.7, 1.8))
    problems = check_job(rows(), META, up)
    assert len(problems) == 1 and "across the job" in problems[0] and "1.4" in problems[0]


def test_loss_trend_single_repeat_compares_halves():
    assert check_job(rows(), META, _wins_per_rep(r0=(1.8, 1.9, 1.2, 1.3))) == []
    assert check_job(rows(), META, _wins_per_rep(r0=(1.8, 1.5, 1.2))) == []
    assert any("loss" in p for p in check_job(rows(), META, _wins_per_rep(r0=(1.2, 1.5, 1.8))))


def test_energy_balance():
    # phases: 80*124.5 + 80*154.1 + 10*30.9 = 22597 uJ vs window 8*e_win
    assert any("balance" in p for p in check_job(rows(e_win=2700.0), META, wins()))


UART_CSV = '''repeat,line
0,"win,0,10,412345,61851750,loss=1.8"
1,"win,0,10,412300,61851000,loss=2.0"
0,"win,1,10,412350,61851800,loss=1.5"
0,"win,2,10,412360,61851900,loss=2.5"
0,noise
x,"win,9,10,1,2"
0
'''


def test_read_uart_csv_groups_by_repeat_keeps_order_and_skips_junk(tmp_path):
    """Junk lines, an unparsable repeat and a truncated row (line cell missing,
    DictReader -> None) are dropped instead of raising."""
    p = tmp_path / "uart.csv"
    p.write_text(UART_CSV)
    out = read_uart_csv(p)
    assert sorted(out) == [0, 1]
    assert [w.nr for w in out[0]] == [0, 1, 2]         # file order
    assert [w.loss for w in out[0]] == [1.8, 1.5, 2.5]
    assert len(out[1]) == 1 and out[1][0].us == 412300
    # feeds check_job unchanged: repeat 0's loss rose, repeat 1 has too few windows
    problems = check_job(rows(), META, out)
    assert [p for p in problems if "loss" in p] == problems != []
    assert "repeat 0" in problems[0]
