from rig.targets import DETECT_ORDER, TARGETS, core_owner, resolve_target


def test_table_rows():
    assert TARGETS["rp2040"].cfg == "target/rp2040.cfg" and TARGETS["rp2040"].khz == 5000
    assert TARGETS["rp2040"].before == () and TARGETS["rp2040"].after == ()
    assert TARGETS["rp2350"].arches == ("arm", "riscv") and TARGETS["rp2350"].recipe == "rp2350"
    assert TARGETS["rp2350"].before == ("set USE_CORE {cm0 cm1 rv0 rv1}",)
    for dut, core in (("stm32f4x", "Cortex-M4"), ("stm32f7x", "Cortex-M7")):
        t = TARGETS[dut]
        assert t.khz is None and t.core_required and t.arches == ("arm",) and t.cores == (core,)
        assert t.after == (f"{dut}.cpu configure -event examine-end "
                           "{ mmw 0xE0042004 0 0x7; mmw 0xE0042008 0x1800 0 }",)
    assert DETECT_ORDER == ("rp2350", "rp2040")


def test_core_owner():
    assert core_owner("Cortex-M7") == "stm32f7x" and core_owner("Cortex-M0+") == "rp2040"
    assert core_owner("Cortex-M33") == "rp2350" and core_owner("Cortex-M3") is None


def test_unknown_name_keeps_todays_recipe():
    t = resolve_target("nrf52")
    assert (t.cfg, t.khz, t.before, t.after, t.recipe, t.arches) == (
        "target/nrf52.cfg", 5000, (), (), "plain", ())
    assert resolve_target("rp2350") is TARGETS["rp2350"]
