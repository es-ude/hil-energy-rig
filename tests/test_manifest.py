import pytest

from rig.manifest import ManifestError, load_manifest, parse_manifest, validate_bundle
from rig.registry import parse_registry

REG = parse_registry('''
[rig-a]
dut = "rp2350"
probe_serial = "P"
ppk2_serial = "K"
wiring = 1
''')

GOOD = '''
[firmware]
elf       = "firmware.elf"
git_sha   = "abc123"
config_id = "har_float32"

[rig]
dut = "rp2350"

[measurement]
n_steps   = 100
repeats   = 10
timeout_s = 600
'''


def test_parse_defaults():
    m = parse_manifest(GOOD)
    assert m.elf == "firmware.elf" and m.rig_id is None
    assert m.seconds_per_repeat == 3.0 and m.repeats == 10


def test_rig_id_and_seconds():
    text = GOOD.replace('dut = "rp2350"', 'dut = "rp2350"\nrig_id = "rig-a"') \
               .replace("timeout_s = 600", "timeout_s = 600\nseconds_per_repeat = 1.5")
    m = parse_manifest(text)
    assert m.rig_id == "rig-a" and m.seconds_per_repeat == 1.5


@pytest.mark.parametrize("line", ["elf ", "git_sha", "config_id", "dut", "repeats", "timeout_s"])
def test_missing_mandatory(line):
    text = "\n".join(l for l in GOOD.splitlines() if not l.startswith(line))
    with pytest.raises(ManifestError, match=line.strip()):
        parse_manifest(text)


@pytest.mark.parametrize("bad", ["n_steps   = 0", "repeats   = 0", "timeout_s = -1"])
def test_non_positive_numbers(bad):
    key = bad.split()[0]
    text = "\n".join(bad if l.startswith(key) else l for l in GOOD.splitlines())
    with pytest.raises(ManifestError, match=key):
        parse_manifest(text)


def test_validate_bundle_ok(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD)
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    assert validate_bundle(tmp_path, REG).config_id == "har_float32"


def test_validate_bundle_missing_elf(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD)
    with pytest.raises(ManifestError, match="firmware.elf"):
        validate_bundle(tmp_path, REG)


def test_validate_bundle_unknown_dut(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD.replace("rp2350", "nrf52"))
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    with pytest.raises(ManifestError, match="nrf52"):
        validate_bundle(tmp_path, REG)


def test_validate_bundle_unknown_rig_id(tmp_path):
    text = GOOD.replace('dut = "rp2350"', 'dut = "rp2350"\nrig_id = "rig-z"')
    (tmp_path / "manifest.toml").write_text(text)
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    with pytest.raises(ManifestError, match="rig-z"):
        validate_bundle(tmp_path, REG)


def test_validate_bundle_rig_dut_mismatch(tmp_path):
    text = GOOD.replace('dut = "rp2350"', 'dut = "rp2040"\nrig_id = "rig-a"')
    (tmp_path / "manifest.toml").write_text(text)
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    with pytest.raises(ManifestError, match="rp2040"):
        validate_bundle(tmp_path, REG)


@pytest.mark.parametrize("bad", ["../x.elf", "sub/fw.elf", "a b.elf", "fw;shutdown.elf", "{x}.elf"])
def test_elf_must_be_plain_filename(bad):
    with pytest.raises(ManifestError, match="filename"):
        parse_manifest(GOOD.replace("firmware.elf", bad))


@pytest.mark.parametrize("bad,key", [("repeats   = 1001", "repeats"), ("timeout_s = 14401", "timeout_s"),
                                     ("timeout_s = 600\nseconds_per_repeat = 61", "seconds_per_repeat")])
def test_upper_bounds(bad, key):
    first = bad.split()[0]
    text = "\n".join(bad if l.startswith(first) else l for l in GOOD.splitlines())
    with pytest.raises(ManifestError, match=key):
        parse_manifest(text)


def test_bundle_rejects_symlinks(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD)
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    (tmp_path / "results").symlink_to(tmp_path.parent)
    with pytest.raises(ManifestError, match="symlink"):
        validate_bundle(tmp_path, REG)


@pytest.mark.parametrize("name", ["results", "job.toml", "cancel.request"])
def test_bundle_rejects_reserved_names(tmp_path, name):
    (tmp_path / "manifest.toml").write_text(GOOD)
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    (tmp_path / name).mkdir() if name == "results" else (tmp_path / name).write_text("x")
    with pytest.raises(ManifestError, match=name):
        validate_bundle(tmp_path, REG)


def test_load_manifest_missing(tmp_path):
    with pytest.raises(ManifestError, match="manifest.toml"):
        load_manifest(tmp_path)


def test_n_steps_optional_and_profile_default():
    m = parse_manifest("\n".join(l for l in GOOD.splitlines() if not l.startswith("n_steps")))
    assert m.n_steps is None and m.profile == "train_steps"


def test_profile_none_and_unknown():
    assert parse_manifest(GOOD.replace("[measurement]", '[measurement]\nprofile = "none"')).profile == "none"
    with pytest.raises(ManifestError, match="profile"):
        parse_manifest(GOOD.replace("[measurement]", '[measurement]\nprofile = "bogus"'))
