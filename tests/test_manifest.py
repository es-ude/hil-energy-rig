import pytest

from rig import manifest as M
from rig.manifest import ManifestError, load_manifest, parse_manifest, validate_bundle
from rig.registry import parse_registry
from tests._elf import write_elf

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
config_id = "my_benchmark"

[rig]
dut = "rp2350"

[measurement]
max_duration_s = 120
timeout_s      = 60
'''


def _set(key_prefix: str, line: str, text: str = GOOD) -> str:
    """GOOD with the line starting with key_prefix replaced by line."""
    return "\n".join(line if l.startswith(key_prefix) else l for l in text.splitlines())


def _add(line: str, text: str = GOOD) -> str:
    return text.replace("[measurement]", f"[measurement]\n{line}")


def test_parse_defaults():
    m = parse_manifest(GOOD)
    assert m == M.Manifest(elf="firmware.elf", git_sha="abc123", config_id="my_benchmark",
                           dut="rp2350", rig_id=None, max_duration_s=120.0, timeout_s=60,
                           start="uart")
    assert isinstance(m.max_duration_s, float) and isinstance(m.timeout_s, int)


def test_constants():
    assert M.MAX_DURATION_S == 14400 and M.MAX_TIMEOUT_S == 3600
    assert M.START_MODES == ("uart", "boot")
    for gone in ("PROFILE_NAMES", "DEFAULT_PROFILE", "MAX_REPEATS", "MAX_SECONDS_PER_REPEAT"):
        assert not hasattr(M, gone), gone


def test_rig_id_fractional_duration_and_boot_mode():
    text = GOOD.replace('dut = "rp2350"', 'dut = "rp2350"\nrig_id = "rig-a"')
    m = parse_manifest(_add('start = "boot"', _set("max_duration_s", "max_duration_s = 0.5", text)))
    assert m.rig_id == "rig-a" and m.max_duration_s == 0.5 and m.start == "boot"


def test_start_uart_explicit():
    assert parse_manifest(_add('start = "uart"')).start == "uart"


@pytest.mark.parametrize("bad", ['"UART"', '"stop"', '""', "1", "true"])
def test_start_mode_rejected(bad):
    with pytest.raises(ManifestError, match=r"start must be one of uart, boot"):
        parse_manifest(_add(f"start = {bad}"))


@pytest.mark.parametrize("line", ["elf ", "git_sha", "config_id", "dut", "max_duration_s", "timeout_s"])
def test_missing_mandatory(line):
    text = "\n".join(l for l in GOOD.splitlines() if not l.startswith(line))
    with pytest.raises(ManifestError, match=f"missing {line.strip()}"):
        parse_manifest(text)


@pytest.mark.parametrize("table", ["firmware", "rig", "measurement"])
def test_missing_table(table):
    text = GOOD.replace(f"[{table}]", "[other]")
    with pytest.raises(ManifestError, match=rf"missing \[{table}\] table"):
        parse_manifest(text)


def test_toml_syntax_error():
    with pytest.raises(ManifestError, match="manifest.toml"):
        parse_manifest(GOOD + "\nthis is = = not toml\n")


@pytest.mark.parametrize("value", ["0", "-1", "0.0", "14400.5", "14401", "nan", "inf",
                                   '"120"', "true"])
def test_max_duration_bounds_and_type(value):
    with pytest.raises(ManifestError, match=r"max_duration_s must be a number in \[1e-05, 14400\]"):
        parse_manifest(_set("max_duration_s", f"max_duration_s = {value}"))


@pytest.mark.parametrize("value", ["0.000009", "1e-6", "5e-324"])
def test_max_duration_below_one_sample_period_is_rejected(value):
    with pytest.raises(ManifestError, match=r"max_duration_s must be at least one sample "
                                            r"period \(1e-05 s at 100 kS/s\)"):
        parse_manifest(_set("max_duration_s", f"max_duration_s = {value}"))


@pytest.mark.parametrize("value,expected", [("14400", 14400.0), ("1e-3", 0.001), ("0.00001", 1e-5), ("0.000016", 1.6e-5), ("30", 30.0)])
def test_max_duration_accepted(value, expected):
    assert parse_manifest(_set("max_duration_s", f"max_duration_s = {value}")).max_duration_s == expected


@pytest.mark.parametrize("value", ["0", "-1", "60.0", '"60"', "true"])
def test_timeout_must_be_positive_int(value):
    with pytest.raises(ManifestError, match="timeout_s must be a positive integer"):
        parse_manifest(_set("timeout_s", f"timeout_s = {value}"))


def test_timeout_upper_bound():
    assert parse_manifest(_set("timeout_s", "timeout_s = 3600")).timeout_s == 3600
    with pytest.raises(ManifestError, match="timeout_s > 3600"):
        parse_manifest(_set("timeout_s", "timeout_s = 3601"))


@pytest.mark.parametrize("line,key,hint", [
    ("repeats = 10", "repeats", "one span per job; set max_duration_s"),
    ("seconds_per_repeat = 3.0", "seconds_per_repeat", "one span per job; set max_duration_s"),
    ('profile = "none"', "profile", "analysis profiles were removed; the rig is generic"),
    ("n_steps = 100", "n_steps", "analysis profiles were removed; the rig is generic"),
])
def test_old_keys_rejected_with_hint(line, key, hint):
    with pytest.raises(ManifestError) as e:
        parse_manifest(_add(line))
    assert key in str(e.value) and hint in str(e.value)


def test_old_manifest_names_the_replacement_not_the_missing_key():
    old = '''
[firmware]
elf = "firmware.elf"
git_sha = "abc"
config_id = "c"
[rig]
dut = "rp2350"
[measurement]
n_steps = 100
repeats = 10
timeout_s = 600
'''
    with pytest.raises(ManifestError, match="no longer supported"):
        parse_manifest(old)


@pytest.mark.parametrize("line,key", [("max_duration = 10", "max_duration"),
                                      ("timeout = 60", "timeout"),
                                      ("start_mode = \"boot\"", "start_mode")])
def test_unknown_measurement_key_rejected(line, key):
    with pytest.raises(ManifestError, match=rf"unknown key\(s\) {key};"):
        parse_manifest(_add(line))


def test_unknown_keys_listed_sorted():
    with pytest.raises(ManifestError, match=r"unknown key\(s\) a_typo, z_typo; allowed: "
                                            r"max_duration_s, timeout_s, start"):
        parse_manifest(_add("z_typo = 1\na_typo = 2"))


def test_validate_bundle_ok(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD)
    write_elf(tmp_path / "firmware.elf")
    m = validate_bundle(tmp_path, REG)
    assert m.config_id == "my_benchmark" and m.max_duration_s == 120.0


REG_RP2040 = parse_registry('''
[rig-b]
dut = "rp2040"
probe_serial = "P"
ppk2_serial = "K"
wiring = 1
''')


def test_riscv_elf_refused_on_rp2040(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD.replace("rp2350", "rp2040"))
    write_elf(tmp_path / "firmware.elf", "riscv")
    with pytest.raises(ManifestError) as e:
        validate_bundle(tmp_path, REG_RP2040)
    assert str(e.value) == "elf is riscv, rp2040 runs arm only"


def test_riscv_elf_accepted_on_rp2350(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD)
    write_elf(tmp_path / "firmware.elf", "riscv")
    assert validate_bundle(tmp_path, REG).dut == "rp2350"


def test_non_elf_refused(tmp_path):
    (tmp_path / "manifest.toml").write_text(GOOD)
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    with pytest.raises(ManifestError, match="not an ELF"):
        validate_bundle(tmp_path, REG)


def test_validate_bundle_rejects_old_manifest(tmp_path):
    (tmp_path / "manifest.toml").write_text(_add("repeats = 10"))
    (tmp_path / "firmware.elf").write_bytes(b"\x7fELF")
    with pytest.raises(ManifestError, match="set max_duration_s"):
        validate_bundle(tmp_path, REG)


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
    write_elf(tmp_path / "firmware.elf")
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


def test_load_manifest_reads_bundle(tmp_path):
    (tmp_path / "manifest.toml").write_text(_add('start = "boot"'))
    assert load_manifest(tmp_path).start == "boot"
