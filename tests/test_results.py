import dataclasses

import numpy as np
import tomllib

from rig.profiles.train_steps import analysis as A
from rig import results as R
from rig.profiles.train_steps import energy as E
from rig.synth import MARKERS, build_period


def _results(n=3):
    cur, bits = build_period()
    # Prepend idle period so the first window has a proper rise edge
    idle_samples = 5000
    cur = np.concatenate([[20000.0] * idle_samples, cur])
    bits = np.concatenate([[0] * idle_samples, bits])
    cur, bits = np.tile(cur, 3), np.tile(bits, 3)
    return [A.analyze_repeat(cur * (1 + 0.01 * i), bits, MARKERS, 10, i, 50000 + i * 60)
            for i in range(n)]


def test_energy_rows_layout():
    rows = E.energy_rows(_results())
    phases = ["window", "forward", "backward", "optim"]
    assert len(rows) == 4 * (3 + 1)
    assert [r["phase"] for r in rows[:4]] == phases
    assert rows[0]["repeat"] == 0 and rows[0]["schema"] == 2
    assert rows[-4]["repeat"] == "agg"
    win = rows[0]
    assert win["n"] == 3 and win["e_step_uJ"] == win["e_uJ"] / 10
    fwd = rows[1]
    assert fwd["n"] == 10 and fwd["e_step_uJ"] == fwd["e_uJ"] and fwd["uart_dt_pct"] == ""


def test_energy_csv_roundtrip(tmp_path):
    p = tmp_path / "energy.csv"
    E.write_energy_csv(p, _results())
    text = p.read_text().splitlines()
    assert text[0].split(",") == E.ENERGY_COLUMNS
    rows = E.read_energy_csv(p)
    assert rows[0]["schema"] == 2 and isinstance(rows[0]["e_uJ"], float)
    assert rows[-1]["repeat"] == "agg" and rows[-1]["phase"] == "optim"


def test_uart_warning_threshold():
    rs = _results()
    assert E.uart_warnings(rs[:1]) == []             # 0.00 %
    warns = E.uart_warnings(rs)                      # repeat 2 deviates ~0.24 %
    assert any("repeat 2" in w for w in warns)


def test_uart_csv(tmp_path):
    p = tmp_path / "uart.csv"
    R.write_uart_csv(p, [("banner", "2026-09-08T12:42:52.001", "boot,x,chip=rp2350"),
                         ("0", "2026-09-08T12:43:01.500", "win,1,10,50038,7505710"),
                         ("1", "2026-09-08T12:43:11.500", "junk, with, commas")])
    lines = p.read_text().splitlines()
    assert lines[0] == "repeat,t,line"
    assert lines[2] == '0,2026-09-08T12:43:01.500,"win,1,10,50038,7505710"'


def test_trace_and_meta(tmp_path):
    cur, bits = build_period()
    R.write_trace(tmp_path / "trace_0.npz", cur, bits)
    z = np.load(tmp_path / "trace_0.npz")
    assert z["current_uA"].dtype == np.float32 and z["bits"].dtype == np.uint8
    assert float(z["dt_s"]) == A.DT_S
    R.write_meta(tmp_path / "meta.toml", {"chip": "rp2350", "wiring": 1, "band": None})
    meta = tomllib.loads((tmp_path / "meta.toml").read_text())
    assert meta == {"chip": "rp2350", "wiring": 1}   # None values are dropped


def test_schema2_cyc_column(tmp_path):
    rs = _results()
    rs[0] = dataclasses.replace(rs[0], cyc={"window": 7500000.0, "forward": 300000.0})
    rows = E.energy_rows(rs)
    assert E.ENERGY_COLUMNS[-1] == "cyc"
    assert rows[0]["cyc"] == 7500000.0 and rows[1]["cyc"] == 300000.0
    assert rows[2]["cyc"] == ""                      # backward: unreported
    p = tmp_path / "energy.csv"
    E.write_energy_csv(p, rs)
    back = E.read_energy_csv(p)
    assert back[0]["cyc"] == 7500000.0 and back[2]["cyc"] == ""


def test_read_schema1_file_still_works(tmp_path):
    p = tmp_path / "energy.csv"
    p.write_text("schema,repeat,phase,n,t_us,e_uJ,i_uA,e_step_uJ,uart_dt_pct\n"
                 "1,0,window,29,50040.0,3095.9,16941.9,309.59,0.004\n")
    rows = E.read_energy_csv(p)
    assert rows[0]["schema"] == 1 and "cyc" not in rows[0]
