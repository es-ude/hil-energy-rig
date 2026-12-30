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
selftest_e_frame_uJ = [100.0, 200.0]
'''
EXAMPLE = pathlib.Path(__file__).resolve().parent.parent / "deploy" / "rigs.toml.example"


def test_parse_two_rigs():
    reg = parse_registry(GOOD)
    a = reg.get("rig-a")
    assert a.dut == "rp2040" and a.wiring == 1 and a.backend == "ppk2"
    assert a.logic_map["d1"] == "GP3"
    assert a.selftest_e_frame_uJ is None and a.selftest_spread_pct == 0.5
    b = reg.get("rig-b")
    assert b.backend == "fake" and b.selftest_e_frame_uJ == (100.0, 200.0)
    assert b.selftest_spread_pct is None


def test_old_band_key_is_rejected():
    """The band of the previous selftest firmware (energy per step) does not
    carry over to the frame energy of signal 7: refuse it, never reinterpret it."""
    with pytest.raises(RegistryError, match="renamed selftest_e_frame_uJ; recalibrate"):
        parse_registry(GOOD.replace("selftest_e_frame_uJ", "selftest_e_step_uJ"))


@pytest.mark.parametrize("band", ["[100.0]", "150.0", "[200.0, 100.0]", '["a", "b"]',
                                  '["x", 200.0]', "[nan, 200.0]", "[100.0, inf]", "[-inf, 200.0]",
                                  "[nan, nan]"])
def test_bad_frame_band_raises(band):
    with pytest.raises(RegistryError, match="selftest_e_frame_uJ"):
        parse_registry(GOOD.replace("[100.0, 200.0]", band))


@pytest.mark.parametrize("spread", ["0", "-0.5", '"x"', "nan", "inf", "-inf", "[0.5]"])
def test_bad_spread_raises(spread):
    """A RegistryError naming rig and key, never a bare ValueError; NaN would
    silently disable the spread check (spread > nan is always False)."""
    with pytest.raises(RegistryError, match=r"\[rig-a\] selftest_spread_pct"):
        parse_registry(GOOD.replace("selftest_spread_pct = 0.5", f"selftest_spread_pct = {spread}"))


def test_bad_band_names_rig_and_key():
    with pytest.raises(RegistryError, match=r"\[rig-b\] selftest_e_frame_uJ"):
        parse_registry(GOOD.replace("[100.0, 200.0]", "[nan, 200.0]"))


def test_example_registry_parses_without_bands():
    """deploy/rigs.toml.example is what install.sh copies to a fresh rig: it
    must load, and carry no selftest numbers until measured on the new firmware."""
    reg = load_registry(EXAMPLE)
    assert sorted(reg.rigs) == ["rig-a", "rig-b", "rig-c", "rig-d"]
    for r in reg.rigs.values():
        assert r.selftest_e_frame_uJ is None and r.selftest_spread_pct is None
        assert r.logic_map["d0"] == "GP2" and r.logic_map["d7"] == "GP9"
        assert not r.dut.startswith("stm32")
    assert "openocd_interface" in EXAMPLE.read_text()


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


def _rig_a_with(line: str) -> str:
    return GOOD.replace("selftest_spread_pct = 0.5", line)


def test_new_keys_default():
    a = parse_registry(GOOD).get("rig-a")
    assert a.openocd_interface == "interface/cmsis-dap.cfg"
    assert a.openocd_target is None


def test_new_keys_override():
    a = parse_registry(_rig_a_with('openocd_interface = "interface/stlink.cfg"\n'
                                   'openocd_target = "target/stm32f4x.cfg"')).get("rig-a")
    assert a.openocd_interface == "interface/stlink.cfg"
    assert a.openocd_target == "target/stm32f4x.cfg"


@pytest.mark.parametrize("key", ["openocd_interface", "openocd_target"])
def test_empty_openocd_keys_raise(key):
    with pytest.raises(RegistryError, match=rf"\[rig-a\] {key}"):
        parse_registry(_rig_a_with(f'{key} = ""'))


def test_unknown_dut_raises():
    with pytest.raises(RegistryError) as e:
        parse_registry(GOOD.replace('"rp2040"', '"nrf52"'))
    assert "nrf52" in str(e.value) and "stm32f7x" in str(e.value)
