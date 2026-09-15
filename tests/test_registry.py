import pathlib
import pytest

from rig.registry import RegistryError, load_registry, parse_registry

GOOD = '''
[rig-a]
dut          = "rp2040"
probe_serial = "E6647C740353882E"
ppk2_serial  = "D1B1D4A83E57"
wiring       = 1
logic_map    = { d0 = "GP2", d1 = "GP3", d2 = "GP4", d3 = "GP5", d4 = "GP6", d5 = "GP7", d6 = "GP8", d7 = "GP9" }
notes        = "connected 2026-09-15"
selftest_spread_pct = 0.5

[rig-b]
dut          = "rp2350"
probe_serial = "E664A836A367AF37"
ppk2_serial  = "AAAA"
wiring       = 3
logic_map    = { d0 = "GP2" }
backend      = "fake"
selftest_e_step_uJ = [100.0, 200.0]
'''


def test_parse_two_rigs():
    reg = parse_registry(GOOD)
    a = reg.get("rig-a")
    assert a.dut == "rp2040" and a.wiring == 1 and a.backend == "ppk2"
    assert a.logic_map["d1"] == "GP3"
    assert a.selftest_e_step_uJ is None and a.selftest_spread_pct == 0.5
    b = reg.get("rig-b")
    assert b.backend == "fake" and b.selftest_e_step_uJ == (100.0, 200.0)
    assert b.selftest_spread_pct is None


def test_bad_spread_raises():
    with pytest.raises(RegistryError, match="selftest_spread_pct"):
        parse_registry(GOOD.replace("selftest_spread_pct = 0.5", "selftest_spread_pct = 0"))


def test_duts_and_matching():
    reg = parse_registry(GOOD)
    assert reg.duts() == {"rp2350", "rp2040"}
    assert [r.rig_id for r in reg.matching("rp2350")] == ["rig-b"]
    assert reg.matching("nrf52") == []


def test_unknown_rig_raises():
    with pytest.raises(RegistryError, match="rig-z"):
        parse_registry(GOOD).get("rig-z")


@pytest.mark.parametrize("missing", ["dut", "probe_serial", "ppk2_serial", "wiring"])
def test_missing_field_raises(missing):
    text = "\n".join(l for l in GOOD.splitlines() if not l.startswith(missing))
    with pytest.raises(RegistryError, match=missing):
        parse_registry(text)


def test_bad_backend_raises():
    with pytest.raises(RegistryError, match="backend"):
        parse_registry(GOOD.replace('backend      = "fake"', 'backend = "usb"'))


def test_load_from_file(tmp_path: pathlib.Path):
    p = tmp_path / "rigs.toml"
    p.write_text(GOOD)
    assert load_registry(p).get("rig-a").ppk2_serial == "D1B1D4A83E57"


def test_load_missing_file(tmp_path):
    with pytest.raises(RegistryError, match="rigs.toml"):
        load_registry(tmp_path / "rigs.toml")
