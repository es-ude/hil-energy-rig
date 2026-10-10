import csv
import tomllib

import pytest

from rig import results as R
from rig.uart import UartLine

T = 1_791_000_000.0      # a wall clock (time.time())


def _rows(path):
    with path.open(newline="") as fh:
        return list(csv.reader(fh))


def test_uart_csv_columns_and_quoting(tmp_path):
    p = tmp_path / "uart.csv"
    u = R.UartCsv(p)
    u.write("pre", UartLine("boot,fw,chip=rp2350", 1.0, T))
    u.write("pre", UartLine("!rig,start", 1.1, T + 0.1234), "start")
    u.write("measure", UartLine("junk, with, commas", 1.2, T + 0.2))
    u.close()
    rows = _rows(p)
    assert rows[0] == ["phase", "t", "line", "event"]
    assert rows[1] == ["pre", R.iso_ms(T), "boot,fw,chip=rp2350", ""]
    assert rows[2][2:] == ["!rig,start", "start"]
    assert rows[3][2] == "junk, with, commas"
    assert p.read_text().splitlines()[3].endswith('"junk, with, commas",')


def test_iso_ms_has_milliseconds():
    s = R.iso_ms(T + 0.25)
    assert s.endswith(".250") and "T" in s


def test_uart_csv_is_readable_before_close(tmp_path):
    """Streamed: a job killed mid-span still leaves what the DUT said."""
    u = R.UartCsv(tmp_path / "uart.csv")
    u.write("preflash", UartLine("old image", 0.5, T))
    u.flush()
    assert _rows(tmp_path / "uart.csv")[1][:1] == ["preflash"]
    u.close()


def test_uart_csv_drops_control_characters(tmp_path):
    """A NUL from a power-on glitch would make csv readers fail ('line contains NUL')."""
    u = R.UartCsv(tmp_path / "uart.csv")
    u.write("pre", UartLine("\x00\x07boot,fw\r", 0.5, T))
    u.close()
    assert _rows(tmp_path / "uart.csv")[1][2] == "boot,fw"


def test_uart_csv_close_is_idempotent_and_final(tmp_path):
    u = R.UartCsv(tmp_path / "uart.csv")
    u.close()
    u.close()
    with pytest.raises(ValueError, match="closed"):
        u.write("post", UartLine("x", 0.0, T))


def test_write_meta_drops_none_at_every_level(tmp_path):
    p = tmp_path / "meta.toml"
    R.write_meta(p, {"chip": "rp2350", "wiring": 1, "band": None,
                     "signals": {"signal 0": {"ppk2": "D0", "gpio": None, "driven": True}},
                     "events": [{"t": "x", "action": "start"}]})
    assert tomllib.loads(p.read_text()) == {
        "chip": "rp2350", "wiring": 1,
        "signals": {"signal 0": {"ppk2": "D0", "driven": True}},
        "events": [{"t": "x", "action": "start"}]}


def test_write_meta_is_atomic(tmp_path, monkeypatch):
    p = tmp_path / "meta.toml"
    R.write_meta(p, {"end_reason": "incomplete"})

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(R.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        R.write_meta(p, {"end_reason": "end"})
    assert tomllib.loads(p.read_text()) == {"end_reason": "incomplete"}
    assert sorted(x.name for x in tmp_path.iterdir()) == ["meta.toml"]   # no temp left


def test_write_meta_unserializable_keeps_the_old_file(tmp_path):
    p = tmp_path / "meta.toml"
    R.write_meta(p, {"a": 1})
    with pytest.raises(TypeError):
        R.write_meta(p, {"a": {1, 2}})
    assert tomllib.loads(p.read_text()) == {"a": 1}


def test_repeat_era_writers_are_gone():
    assert not hasattr(R, "write_trace") and not hasattr(R, "write_uart_csv")


def test_apply_total_row_mirrors_and_drops_stale_values():
    """rig-run and rig-analyze share it: meta follows channels.csv's total row,
    and an empty cell removes the key instead of keeping an old value."""
    meta = {"energy_uJ": 1.0, "i_mean_uA": 2.0, "other": 3}
    R.apply_total_row(meta, {"e_high_total_uJ": 5000.0, "i_high_uA": "900.5"})
    assert meta == {"energy_uJ": 5000.0, "i_mean_uA": 900.5, "other": 3}
    R.apply_total_row(meta, {"e_high_total_uJ": "", "i_high_uA": ""})
    assert meta == {"other": 3}
