import pytest

from rig.profiles import DEFAULT, get_profile
from rig.uart import parse_banner

BOOT = "boot,fw,chip=rp2350,sys_clk_khz=150000,dwt_cyccnt=yes"


def test_registry():
    assert get_profile(None).NAME == DEFAULT == "train_steps"
    assert get_profile("none").NAME == "none"
    with pytest.raises(KeyError):
        get_profile("nope")


def test_triggers():
    spec = parse_banner([BOOT, "spec,steps_per_window=1,chan=D0:window|D5:x"])
    assert get_profile("train_steps").trigger(spec) == 0
    assert get_profile("none").trigger(spec) is None


def test_manifest_names_match_profiles():
    from rig.manifest import PROFILE_NAMES
    from rig.profiles import PROFILES
    assert set(PROFILE_NAMES) == set(PROFILES)
