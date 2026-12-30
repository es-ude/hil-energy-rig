"""deploy/install.sh: the stage gate and the one-time migration (spec §11.3).

The script is sourced with RIG_INSTALL_LIB=1, which defines the functions and
returns before the root check; nothing here runs stage 1 (it would clone into
the real DEST) or needs root. Old names are read from the script itself, so
they stay in the migration code only (spec §11.4).
"""
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tomllib

import pytest

ROOT = pathlib.Path(__file__).parents[1]
INSTALL = ROOT / "deploy" / "install.sh"
MIGRATE = ROOT / "deploy" / "migrate_registry.py"
# /bin/bash on macOS is bash 3.2; the functions stay in that subset.
BASH = os.environ.get("RIG_TEST_BASH") or ("/bin/bash" if os.path.exists("/bin/bash") else "bash")


def lib(snippet: str, *args: str) -> subprocess.CompletedProcess:
    """Run `snippet` in bash after sourcing install.sh (definitions only); args are $1..."""
    return subprocess.run([BASH, "-c", f'RIG_INSTALL_LIB=1 . "$0"; {snippet}', str(INSTALL), *args],
                          capture_output=True, text=True, timeout=30)


def var(name: str) -> str:
    r = lib(f'printf "%s" "${name}"')
    assert r.returncode == 0, r.stderr
    return r.stdout


def stage(env: str, script: pathlib.Path, dest: pathlib.Path) -> str:
    r = lib('install_stage "$1" "$2" "$3"', env, str(script), str(dest))
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_constants():
    assert var("DEST") == "/opt/hil-energy-rig"
    assert var("CONF") == "/etc/hil-energy-rig"
    assert var("REGISTRY") == "/srv/rig/registry/rigs.toml"
    assert var("REPO") == "git@github.com:es-ude/hil-energy-rig.git"
    assert var("OLD_DEST") not in ("", var("DEST"))
    assert var("OLD_CONF") not in ("", var("CONF"))


def test_sourcing_stops_before_the_root_check():
    r = lib("echo sourced")
    assert r.returncode == 0 and r.stdout == "sourced\n" and "run as root" not in r.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="the root check passes as root")
def test_running_it_still_needs_root():
    r = subprocess.run([BASH, str(INSTALL)], capture_output=True, text=True, timeout=30,
                       env={k: v for k, v in os.environ.items() if k != "RIG_INSTALL_LIB"})
    assert r.returncode == 1 and "run as root" in r.stderr


@pytest.fixture
def trees(tmp_path):
    """New and old checkouts, each with deploy/install.sh."""
    new, old = tmp_path / "opt" / "new", tmp_path / "opt" / "old"
    for d in (new, old):
        (d / "deploy").mkdir(parents=True)
        (d / "deploy" / "install.sh").write_text("#!/bin/bash\n")
    return new, old


def test_gate_stage2_only_from_the_new_dest(trees):
    new, old = trees
    assert stage("2", new / "deploy" / "install.sh", new) == "2"
    assert stage("", new / "deploy" / "install.sh", new) == "1"
    assert stage("1", new / "deploy" / "install.sh", new) == "1"


def test_gate_handover_from_an_old_install_lands_in_stage1(trees):
    # An installer before v0.5.0 execs the new script from its own DEST with
    # RIG_INSTALL_STAGE=2: stage 1 must run (clone into the new DEST, re-exec).
    new, old = trees
    assert stage("2", old / "deploy" / "install.sh", new) == "1"


def test_gate_resolves_symlinks_on_both_sides(trees, tmp_path):
    new, _ = trees
    (tmp_path / "opt-link").symlink_to(tmp_path / "opt")
    linked = tmp_path / "opt-link" / "new"
    assert stage("2", new / "deploy" / "install.sh", linked) == "2"
    assert stage("2", linked / "deploy" / "install.sh", new) == "2"
    # rig-install is a symlink in /usr/local/bin: its dirname is not DEST/deploy,
    # so it starts in stage 1 (which is what an unset RIG_INSTALL_STAGE does anyway).
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "rig-install").symlink_to(new / "deploy" / "install.sh")
    assert stage("2", tmp_path / "bin" / "rig-install", new) == "1"


def test_gate_missing_dest_is_stage1(trees, tmp_path):
    new, _ = trees
    assert stage("2", new / "deploy" / "install.sh", tmp_path / "nowhere") == "1"


def test_script_order_gate_migrations_config_check_restart():
    text = INSTALL.read_text()
    assert 'install_stage "${RIG_INSTALL_STAGE:-}" "$0" "$DEST")" != 2 ]' in text
    assert 'RIG_INSTALL_STAGE=2 exec bash "$DEST/deploy/install.sh" "$REF"' in text
    order = [text.index(s) for s in (
        'install_stage "${RIG_INSTALL_STAGE:-}"',
        'migrate_old_config ""',
        'step "config (existing',
        '"$UV" sync --no-dev',
        'REGISTRY_FILE=$(registry_file "" "$DEST/.venv/bin/python")',   # the registry rigd.toml names
        'seed_registry "$REGISTRY_FILE"\n',            # the file rigd.toml names, not the default path
        'migrate_registry "$REGISTRY_FILE" "$DEST/.venv/bin/python" || {',   # needs the new venv; stops on failure
        'load_registry(load_config().registry)',      # the config check with the new venv
        'step "selftest firmware"',
        # old udev rules go only once the new rule is in place, before the reload:
        # an abort earlier leaves the old rules (and the old rigd) working
        'install -m 644 "$SRC/udev/70-hil-energy-rig.rules"',
        'remove_old_files "" $OLD_UDEV_FILES',
        'udevadm control --reload-rules',
        'step "systemd',                               # units swapped only after it passed
        'install -m 644 "$SRC/deploy/hil-energy-rig.sh" /etc/profile.d/hil-energy-rig.sh',
        'remove_old_files "" $OLD_PROFILE_FILES',
        "systemctl restart rigd",
    )]
    assert order == sorted(order)
    assert text.count("remove_old_files \"\" ") == 2     # only the two calls above
    assert 'ln -sfn "$DEST/deploy/install.sh" /usr/local/bin/rig-install' in text
    assert 'ln -sfn "$DEST/.venv/bin/rigctl" /usr/local/bin/rigctl' in text
    assert 'install -m 644 "$SRC/udev/70-hil-energy-rig.rules"' in text
    assert 'install -m 644 "$SRC/deploy/hil-energy-rig.sh" /etc/profile.d/hil-energy-rig.sh' in text


def test_bash_syntax():
    r = subprocess.run([BASH, "-n", str(INSTALL)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_shellcheck_clean():
    if not shutil.which("shellcheck"):
        pytest.skip("shellcheck not installed")
    r = subprocess.run(["shellcheck", "-s", "bash", "-S", "warning", str(INSTALL)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


# --- RISC-V toolchain lookup --------------------------------------------------------

def fake_tool(path: pathlib.Path, mode: int = 0o755) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(mode)


def riscv(search: str) -> str:
    r = lib('riscv_toolchain "$1" || echo "rc=$?"', search)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_riscv_toolchain_prefers_the_sdk_order(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    fake_tool(a / "riscv-none-elf-gcc")
    fake_tool(b / "riscv32-pico-elf-gcc")
    assert riscv(f"::{a}:{b}") == f"riscv32-pico-elf {b}\n"


def test_riscv_toolchain_skips_non_executables(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    fake_tool(a / "riscv32-pico-elf-gcc", 0o644)
    fake_tool(b / "riscv32-unknown-elf-gcc")
    assert riscv(f"{a}:{b}") == f"riscv32-unknown-elf {b}\n"


def test_riscv_toolchain_none(tmp_path):
    assert riscv(str(tmp_path)) == "rc=1\n"


def test_riscv_build_cannot_abort_the_install():
    # install.sh runs under set -euo pipefail and no test runs its main body: a bare
    # assignment of a failing lookup would end the install on a host without the toolchain.
    text = INSTALL.read_text()
    assert 'if rv=$(riscv_toolchain "' in text
    assert text.count("$(riscv_toolchain") == 1
    (lookup,) = [line for line in text.splitlines() if line.lstrip().startswith("ADMIN_PATH=")]
    assert lookup.endswith("|| true)")
    # A bare cmake failure would stop the install after the new code is in place
    # but before the rigd restart.
    (build,) = [line for line in text.replace("\\\n", " ").splitlines()
                if "-DPICO_PLATFORM=rp2350-riscv" in line]
    assert build.lstrip().startswith("if as_admin cmake -S ")
    assert re.search(r"\s&& as_admin cmake --build \S+ --target rig_selftest >/dev/null; then$",
                     build)


# --- migration ------------------------------------------------------------------

@pytest.fixture
def old_root(tmp_path):
    """A filesystem root with an install from before v0.5.0."""
    root = tmp_path / "root"
    old_conf = root / var("OLD_CONF").lstrip("/")
    old_conf.mkdir(parents=True)
    old_dest = var("OLD_DEST")
    (old_conf / "rigd.toml").write_text(
        f'spool = "/srv/rig/spool"\nnotify_hook = "/usr/local/bin/rig-telegram 4711"\n'
        f'rig_run = ["{old_dest}/.venv/bin/rig-run"]\n')
    (old_conf / "rigd.toml").chmod(0o644)
    (old_conf / "telegram.token").write_text("123:abc\n")
    (old_conf / "telegram.token").chmod(0o640)
    (old_conf / "install.env").write_text(f"ADMIN=leo\nDEST={old_dest}\nREF=v0.4.1\n")
    for f in old_files():
        p = root / f.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("old\n")
    (root / old_dest.lstrip("/") / ".venv").mkdir(parents=True)
    return root


def old_files() -> list[str]:
    return var("OLD_UDEV_FILES").split() + var("OLD_PROFILE_FILES").split()


def migrate(root: pathlib.Path) -> subprocess.CompletedProcess:
    """Both halves of the migration, in the installer's order."""
    r = lib('migrate_old_config "$1" && remove_old_files "$1" $OLD_UDEV_FILES && '
            'remove_old_files "$1" $OLD_PROFILE_FILES', str(root))
    assert r.returncode == 0, r.stderr
    return r


def test_old_file_lists():
    assert [pathlib.PurePath(f).parent.as_posix() for f in var("OLD_UDEV_FILES").split()] \
        == ["/etc/udev/rules.d"] * 2
    assert [pathlib.PurePath(f).parent.as_posix() for f in var("OLD_PROFILE_FILES").split()] \
        == ["/etc/profile.d"]


def test_config_migration_leaves_the_old_udev_and_profile_files(old_root):
    """Stage 2 copies the config early; an abort before the new udev rule and
    profile.d file are installed must not leave the host without either."""
    r = lib('migrate_old_config "$1"', str(old_root))
    assert r.returncode == 0, r.stderr
    assert (old_root / "etc" / "hil-energy-rig" / "rigd.toml").is_file()
    for f in old_files():
        assert (old_root / f.lstrip("/")).read_text() == "old\n", f
    assert "removed" not in r.stdout


def test_remove_old_files_removes_only_the_named_ones(old_root):
    r = lib('remove_old_files "$1" $OLD_UDEV_FILES', str(old_root))
    assert r.returncode == 0, r.stderr
    for f in var("OLD_UDEV_FILES").split():
        assert not (old_root / f.lstrip("/")).exists() and f"removed {f}" in r.stdout
    for f in var("OLD_PROFILE_FILES").split():
        assert (old_root / f.lstrip("/")).exists()
    r = lib('remove_old_files "$1" $OLD_UDEV_FILES', str(old_root))
    assert r.returncode == 0 and r.stdout == ""        # idempotent, quiet


def test_migration_copies_config_and_token(old_root):
    r = migrate(old_root)
    conf = old_root / "etc" / "hil-energy-rig"
    toml = (conf / "rigd.toml").read_text()
    assert 'rig_run = ["/opt/hil-energy-rig/.venv/bin/rig-run"]' in toml
    assert var("OLD_DEST") not in toml
    assert 'notify_hook = "/usr/local/bin/rig-telegram 4711"' in toml
    assert (conf / "rigd.toml").stat().st_mode & 0o777 == 0o644
    assert (conf / "telegram.token").read_text() == "123:abc\n"
    assert (conf / "telegram.token").stat().st_mode & 0o777 == 0o640   # owner: only as root, untested
    assert not (conf / "install.env").exists()       # written fresh by the installer, not copied
    assert not list(conf.glob("*.tmp"))
    assert "copied" in r.stdout and "remove it by hand" in r.stdout


def test_migration_removes_old_profile_and_udev_files(old_root):
    r = migrate(old_root)
    for f in old_files():
        assert not (old_root / f.lstrip("/")).exists(), f
        assert f"removed {f}" in r.stdout


def test_migration_leaves_the_old_install_in_place(old_root):
    old_conf = old_root / var("OLD_CONF").lstrip("/")
    before = (old_conf / "rigd.toml").read_text()
    migrate(old_root)
    assert (old_conf / "rigd.toml").read_text() == before
    assert (old_conf / "telegram.token").exists()
    assert (old_root / var("OLD_DEST").lstrip("/") / ".venv").is_dir()


def test_migration_is_idempotent_and_keeps_later_edits(old_root):
    migrate(old_root)
    new = old_root / "etc" / "hil-energy-rig" / "rigd.toml"
    new.write_text(new.read_text() + "poll_s = 1.0\n")      # the admin edits the new file
    r = migrate(old_root)
    assert "poll_s = 1.0" in new.read_text()
    assert "copied" not in r.stdout and "removed" not in r.stdout


def test_migration_never_overwrites_existing_new_files(old_root):
    conf = old_root / "etc" / "hil-energy-rig"
    conf.mkdir(parents=True)
    (conf / "rigd.toml").write_text('spool = "/elsewhere"\n')
    r = migrate(old_root)
    assert (conf / "rigd.toml").read_text() == 'spool = "/elsewhere"\n'
    assert (conf / "telegram.token").read_text() == "123:abc\n"       # this one was missing
    assert re.search(r"copied \S+/telegram\.token", r.stdout)
    assert not re.search(r"copied \S+/rigd\.toml", r.stdout)


def test_migration_on_a_fresh_host_is_quiet(tmp_path):
    r = migrate(tmp_path)
    assert r.stdout == ""
    assert (tmp_path / "etc" / "hil-energy-rig").is_dir()


# --- registry migration (selftest_e_step_uJ is rejected from v0.5.0 on) -----------

PREFIX = "# removed in v0.5.0, recalibrate: "

OLD_REGISTRY = """\
# selftest_e_step_uJ comes from the first rigctl selftest runs per rig
[rig-a]
dut          = "rp2040"
probe_serial = "P1"
ppk2_serial  = "K1"
wiring       = 1
logic_map    = { d0 = "GP2", d7 = "GP9" }
# rigctl selftest: E_step median must fall in this band.
selftest_e_step_uJ = [404.0, 422.0]
selftest_spread_pct = 0.5

[rig-b]
dut          = "rp2350"
probe_serial = "P2"
ppk2_serial  = "K2"
wiring       = 1
  selftest_e_step_uJ=[
    293.0,
    303.0,
  ]
selftest_spread_pct = 0.2
"""


@pytest.fixture
def registry(tmp_path):
    p = tmp_path / var("REGISTRY").lstrip("/")
    p.parent.mkdir(parents=True)
    p.write_text(OLD_REGISTRY)
    p.chmod(0o644)
    return p


# install.sh resolves the registry file, then migrates it, both with "$DEST/.venv/bin/python";
# the test venv's interpreter stands in for it.
RESOLVE_AND_MIGRATE = 'f=$(registry_file "$1" "$2") && migrate_registry "$f" "$2"'


def migrate_reg(root: pathlib.Path) -> subprocess.CompletedProcess:
    r = lib(RESOLVE_AND_MIGRATE, str(root), sys.executable)
    assert r.returncode == 0, r.stderr
    return r


def migrate_file(path: pathlib.Path) -> subprocess.CompletedProcess:
    """deploy/migrate_registry.py on one file, the way migrate_registry runs it."""
    return subprocess.run([sys.executable, "-I", str(MIGRATE), str(path)],
                          capture_output=True, text=True, timeout=30)


def commented(old: str, new: str) -> list[int]:
    """0-based numbers of the lines that got the prefix; every other line must be unchanged."""
    a, b = old.split("\n"), new.split("\n")
    assert len(a) == len(b)
    assert all(y in (x, PREFIX + x) for x, y in zip(a, b))
    return [i for i, (x, y) in enumerate(zip(a, b)) if x != y]


def test_registry_bands_are_commented_out(tmp_path, registry):
    r = migrate_reg(tmp_path)
    text = registry.read_text()
    data = tomllib.loads(text)                         # still valid TOML, multi-line array included
    assert "selftest_e_step_uJ" not in data["rig-a"] and "selftest_e_step_uJ" not in data["rig-b"]
    assert data["rig-a"]["selftest_spread_pct"] == 0.5 and data["rig-b"]["selftest_spread_pct"] == 0.2
    assert data["rig-a"]["logic_map"] == {"d0": "GP2", "d7": "GP9"}
    assert PREFIX + "selftest_e_step_uJ = [404.0, 422.0]\n" in text
    for line in ("  selftest_e_step_uJ=[", "    293.0,", "    303.0,", "  ]"):
        assert f"{PREFIX}{line}\n" in text                # old numbers stay readable
    assert registry.stat().st_mode & 0o777 == 0o644
    assert not list(registry.parent.glob("*.tmp"))
    (backup,) = registry.parent.glob("rigs.toml.bak-*")
    assert backup.read_text() == OLD_REGISTRY
    assert "commented out 2 selftest_e_step_uJ band(s)" in r.stdout and backup.name in r.stdout
    assert "rigctl selftest" in r.stdout and "selftest_e_frame_uJ" in r.stdout


def test_registry_migration_keeps_every_other_line(tmp_path, registry):
    migrate_reg(tmp_path)
    assert commented(OLD_REGISTRY, registry.read_text()) == [8, 16, 17, 18, 19]


def test_registry_migration_is_idempotent(tmp_path, registry):
    migrate_reg(tmp_path)
    once = registry.read_text()
    r = migrate_reg(tmp_path)
    assert registry.read_text() == once and r.stdout == "" and r.stderr == ""
    assert len(list(registry.parent.glob("rigs.toml.bak-*"))) == 1     # no second backup


def test_registry_without_bands_or_missing_is_left_alone(tmp_path):
    assert migrate_reg(tmp_path).stdout == ""         # fresh host: the config step installs it later
    p = tmp_path / var("REGISTRY").lstrip("/")
    p.parent.mkdir(parents=True)
    clean = "[rig-a]\ndut = \"rp2040\"\n# selftest_e_step_uJ = [1.0, 2.0]\nselftest_e_frame_uJ = [1.0, 2.0]\n"
    p.write_text(clean)
    assert migrate_reg(tmp_path).stdout == ""
    assert p.read_text() == clean
    assert [q.name for q in p.parent.iterdir()] == ["rigs.toml"]


def test_migrated_registry_loads_with_the_new_code(tmp_path, registry):
    # The point of the migration: rigd's load_registry must accept the result
    # (Task 9 rejects selftest_e_step_uJ, so without the migration this raises).
    from rig.registry import RegistryError, parse_registry
    with pytest.raises(RegistryError, match="selftest_e_frame_uJ"):
        parse_registry(OLD_REGISTRY)
    migrate_reg(tmp_path)
    reg = parse_registry(registry.read_text())
    assert sorted(reg.rigs) == ["rig-a", "rig-b"]


def test_single_line_array_with_brackets_in_its_comment(tmp_path):
    p = tmp_path / "rigs.toml"
    old = ('[rig-a]\ndut = "rp2040"\n'
           'selftest_e_step_uJ = [404.0, 422.0]   # warm median 414, band [404, 422]\n'
           'selftest_spread_pct = 0.5\n')
    p.write_text(old)
    r = migrate_file(p)
    assert r.returncode == 0, r.stderr
    assert commented(old, p.read_text()) == [2]
    assert tomllib.loads(p.read_text()) == {"rig-a": {"dut": "rp2040", "selftest_spread_pct": 0.5}}


def test_multi_line_array_with_brackets_in_comments(tmp_path):
    # A line-based "ends at the first ]" rule stops in the first comment and
    # leaves `404.0,` behind as broken TOML.
    p = tmp_path / "rigs.toml"
    old = ("[rig-a]\n"
           "selftest_e_step_uJ = [   # was [400.0, 420.0] before 2026-09-15\n"
           "    404.0,   # cold ]\n"
           "    # [x, y] = [cold, warm]\n"
           "    422.0,\n"
           "]  # end [\n"
           "selftest_spread_pct = 0.5\n")
    p.write_text(old)
    r = migrate_file(p)
    assert r.returncode == 0, r.stderr
    assert commented(old, p.read_text()) == [1, 2, 3, 4, 5]
    assert tomllib.loads(p.read_text()) == {"rig-a": {"selftest_spread_pct": 0.5}}


def test_brackets_in_strings_and_a_look_alike_inside_a_string(tmp_path):
    p = tmp_path / "rigs.toml"
    old = ('[rig-a]\n'
           'notes = "band ] closed [ here"\n'
           'selftest_e_step_uJ = [\n'
           "    'x]',\n"
           '    "y]\\"[",\n'
           '    404.0,\n'
           ']\n'
           'info = """\n'
           'selftest_e_step_uJ = [1.0, 2.0]\n'
           ']"""\n'
           "selftest_spread_pct = 0.5\n")
    p.write_text(old)
    r = migrate_file(p)
    assert r.returncode == 0, r.stderr
    assert commented(old, p.read_text()) == [2, 3, 4, 5, 6]     # the string body stays as it is
    rig = tomllib.loads(p.read_text())["rig-a"]
    assert rig == {"notes": "band ] closed [ here",
                   "info": "selftest_e_step_uJ = [1.0, 2.0]\n]", "selftest_spread_pct": 0.5}


def test_crlf_line_endings_survive(tmp_path):
    p = tmp_path / "rigs.toml"
    old = '[rig-a]\r\nselftest_e_step_uJ = [\r\n  1.0,\r\n  2.0,\r\n]\r\nwiring = 1\r\n'
    p.write_bytes(old.encode())
    assert migrate_file(p).returncode == 0
    assert commented(old, p.read_bytes().decode()) == [1, 2, 3, 4]    # read_text() would drop the \r


@pytest.mark.parametrize("text, reason", [
    # inline table and dotted key: not a plain assignment line, so the admin edits it
    ('[rigs]\nrig-a = { dut = "rp2040", selftest_e_step_uJ = [1.0, 2.0] }\n', "by hand"),
    ('[rig-a]\nlimits.selftest_e_step_uJ = [1.0, 2.0]\n', "by hand"),
    ('[rig-a]\nselftest_e_step_uJ = [1.0,\n', "not valid TOML"),
])
def test_failure_leaves_the_file_untouched(tmp_path, text, reason):
    p = tmp_path / var("REGISTRY").lstrip("/")
    p.parent.mkdir(parents=True)
    p.write_text(text)
    p.chmod(0o640)
    r = lib(RESOLVE_AND_MIGRATE + ' || { echo "stopped with $?"; exit 1; }; echo "went on"',
            str(tmp_path), sys.executable)
    assert r.returncode == 1 and r.stdout == "stopped with 1\n"   # install.sh stops here
    assert reason in r.stderr and f"{p} is unchanged" in r.stderr
    assert p.read_text() == text and p.stat().st_mode & 0o777 == 0o640
    assert [q.name for q in p.parent.iterdir()] == ["rigs.toml"]   # no backup, no temp file


def write_rigd_toml(root: pathlib.Path, registry: str | None) -> pathlib.Path:
    conf = root / var("CONF").lstrip("/") / "rigd.toml"
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text('spool = "/srv/rig/spool"\nlog = "/srv/rig/logs/rigd.log"\n'
                    + (f'registry = "{registry}"\n' if registry else ""))
    return conf


def test_registry_file_is_the_one_rigd_toml_names(tmp_path):
    """rigd.toml may set registry = ...; the config check loads that file, so
    the migration must treat that one, not the default path."""
    write_rigd_toml(tmp_path, "/srv/other/rigs.toml")
    r = lib('registry_file "$1" "$2"', str(tmp_path), sys.executable)
    assert r.returncode == 0, r.stderr
    assert r.stdout == f"{tmp_path}/srv/other/rigs.toml\n"


def test_registry_file_without_rigd_toml_is_the_default(tmp_path):
    r = lib('registry_file "$1" "$2"', str(tmp_path), sys.executable)
    assert r.returncode == 0, r.stderr
    assert r.stdout == f"{tmp_path}{var('REGISTRY')}\n"


def test_registry_file_fails_on_a_broken_rigd_toml(tmp_path):
    write_rigd_toml(tmp_path, None)                         # registry missing
    r = lib('registry_file "$1" "$2" || echo "failed with $?"', str(tmp_path), sys.executable)
    assert r.stdout == "failed with 1\n" and "missing registry" in r.stderr


def test_registry_file_fails_on_a_relative_registry(tmp_path):
    write_rigd_toml(tmp_path, "registry/rigs.toml")
    r = lib('registry_file "$1" "$2" || echo "failed with $?"', str(tmp_path), sys.executable)
    assert r.stdout == "failed with 1\n" and "absolute" in r.stderr


def test_migration_treats_the_configured_registry(tmp_path):
    custom = tmp_path / "srv" / "other" / "rigs.toml"
    default = tmp_path / var("REGISTRY").lstrip("/")
    for p in (custom, default):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(OLD_REGISTRY)
    write_rigd_toml(tmp_path, "/srv/other/rigs.toml")
    migrate_reg(tmp_path)
    assert commented(OLD_REGISTRY, custom.read_text())
    assert default.read_text() == OLD_REGISTRY                       # not the one rigd loads
    assert sorted(q.name for q in default.parent.iterdir()) == ["rigs.toml"]


SEED = 'install() { printf "install %s\\n" "$*"; }; SRC=/src; seed_registry "$1"'


def test_seed_registry_installs_the_example_at_the_given_file(tmp_path):
    f = tmp_path / "elsewhere" / "rigs.toml"
    r = lib(SEED, str(f))                          # `install` is stubbed: no root needed
    assert r.returncode == 0, r.stderr
    assert r.stdout == f"install -D -m 644 -o root /src/deploy/rigs.toml.example {f}\n"


def test_seed_registry_leaves_an_existing_file_alone(tmp_path):
    f = tmp_path / "rigs.toml"
    f.write_text("keep")
    r = lib(SEED, str(f))
    assert r.returncode == 0 and r.stdout == "" and f.read_text() == "keep"


def test_installer_seeds_only_the_configured_registry():
    """The config step no longer seeds the default path; seeding follows the
    resolution of the file rigd.toml names, after the venv exists."""
    text = INSTALL.read_text()
    assert text.count("rigs.toml.example") == 1           # seed_registry only
    assert '"$REGISTRY"' not in text.split('step "config (existing')[1].split('step "venv')[0]


def test_installer_names_the_migrated_file_on_failure():
    text = INSTALL.read_text()
    assert 'echo "fix $REGISTRY_FILE by hand (comment out selftest_e_step_uJ)' in text
    assert re.search(r"""^\s+path=\$\(RIG_CONFIG=\$conf "\$2" -P -c '""", text, re.M)


# --- the files the installer deploys ------------------------------------------------

NEW_PATH_FILES = [
    "deploy/hil-energy-rig.sh", "deploy/rig-telegram", "deploy/rig-version-check",
    "deploy/rigd.toml.example", "deploy/systemd/rigd.service", "deploy/systemd/rig-notify@.service",
    "deploy/systemd/rig-version-check.service", "deploy/systemd/rig-version-check.timer",
    "udev/70-hil-energy-rig.rules", "client/rig.env.example", "rig/config.py",
    "deploy/migrate_registry.py",
]


@pytest.mark.parametrize("rel", NEW_PATH_FILES)
def test_deployed_files_name_no_old_path(rel):
    text = (ROOT / rel).read_text()
    for old in (var("OLD_DEST"), var("OLD_CONF")):
        assert old not in text, f"{rel} still names {old}"


def test_renamed_files():
    assert {p.name for p in (ROOT / "udev").iterdir()} == {"70-hil-energy-rig.rules"}
    assert {p.name for p in (ROOT / "deploy").glob("*.sh")} == {"install.sh", "add-rig-user.sh",
                                                                 "hil-energy-rig.sh"}


def test_deployed_files_use_the_new_paths():
    def read(rel):
        return (ROOT / rel).read_text()
    assert "PATH=\"$PATH:/opt/hil-energy-rig/.venv/bin\"" in read("deploy/hil-energy-rig.sh")
    assert "RIG_TELEGRAM_TOKEN_FILE:-/etc/hil-energy-rig/telegram.token}" in read("deploy/rig-telegram")
    assert "RIG_VC_ENV:-/etc/hil-energy-rig/install.env}" in read("deploy/rig-version-check")
    assert 'rig_run = ["/opt/hil-energy-rig/.venv/bin/rig-run"]' in read("deploy/rigd.toml.example")
    rigd = read("deploy/systemd/rigd.service")
    assert "Description=hil-energy-rig job spooler" in rigd
    assert "Environment=RIG_CONFIG=/etc/hil-energy-rig/rigd.toml" in rigd
    assert "WorkingDirectory=/opt/hil-energy-rig\n" in rigd
    assert "ExecStart=/opt/hil-energy-rig/.venv/bin/rigd\n" in rigd
    notify = read("deploy/systemd/rig-notify@.service")
    assert "Environment=RIG_CONFIG=/etc/hil-energy-rig/rigd.toml" in notify
    assert "ExecStart=/opt/hil-energy-rig/.venv/bin/python -c " in notify
    assert ("Description=hil-energy-rig: compare installed version with newest GitHub tag"
            in read("deploy/systemd/rig-version-check.service"))
    assert "Description=Daily check for a newer hil-energy-rig release" in read("deploy/systemd/rig-version-check.timer")
    assert "# RIG_RIGCTL=/opt/hil-energy-rig/.venv/bin/rigctl" in read("client/rig.env.example")
    assert "~/.config/hil-energy-rig/rig.env" in read("client/rig.env.example")


# --- venv interpreter must not import the caller's checkout ---------------------------

def test_venv_python_runs_without_the_cwd_on_sys_path():
    # `python -c` puts the cwd on sys.path; from a checkout root that would shadow the
    # installed rig package. -P drops it (-I implies it).
    text = INSTALL.read_text()
    config_check = re.search(r'^if ! .*"\$DEST/\.venv/bin/python" (\S+) -c \'', text, re.M)
    assert config_check and config_check.group(1) == "-P"
    assert re.search(r'^\s+"\$2" -I "\$HERE/migrate_registry\.py"', text, re.M)
    for line in text.splitlines():
        if re.search(r'\.venv/bin/python"? -[A-Za-z]*[cm]\b|\.venv/bin/python"? \S+\.py', line):
            assert " -P " in line or " -I " in line, line


def test_failed_replace_leaves_no_backup_or_temp_file(tmp_path, monkeypatch):
    import importlib.util
    import datetime
    spec = importlib.util.spec_from_file_location("migrate_registry", MIGRATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def boom(*a):
        raise OSError("disk full")

    monkeypatch.setattr(mod.os, "replace", boom)
    p = tmp_path / "rigs.toml"
    p.write_text(OLD_REGISTRY)
    p.chmod(0o640)
    with pytest.raises(OSError):
        mod.migrate(p, datetime.date(2026, 10, 9))
    assert p.read_text() == OLD_REGISTRY and p.stat().st_mode & 0o777 == 0o640
    assert [q.name for q in tmp_path.iterdir()] == ["rigs.toml"]
