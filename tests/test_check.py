from rig.check import check_job
from rig.uart import WinLine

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
    return {rep: [WinLine(i, 10, 412345, 61851750, {"loss": str(l)})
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


def test_cycles_disagree_with_marker_duration():
    # 300000 cycles at 150 MHz = 2000 us, matches; 310000 = 2066.7 us, 3.3 % off
    assert check_job(rows(fwd_cyc=300000.0), META, wins()) == []
    assert any("forward" in p and "cycles" in p
               for p in check_job(rows(fwd_cyc=310000.0), META, wins()))


def test_missing_or_zero_cycles_are_not_a_problem():
    r = rows()
    for x in r:
        x["cyc"] = ""
    assert check_job(r, META, wins()) == []
    assert check_job(rows(fwd_cyc=0.0), META, wins()) == []     # RP2040: no DWT


def test_loss_must_decrease():
    assert any("loss" in p for p in check_job(rows(), META, wins((1.2, 1.5, 1.8))))
    assert check_job(rows(), META, wins((1.2, 1.9))) == []      # < 3 windows: skipped
    assert check_job(rows(), META, {}) == []                    # no loss reported


def test_energy_balance():
    # phases: 80*124.5 + 80*154.1 + 10*30.9 = 22597 uJ vs window 8*e_win
    assert any("balance" in p for p in check_job(rows(e_win=2700.0), META, wins()))
