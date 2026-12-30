import os

import rig


def test_version_is_semver():
    parts = rig.__version__.split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts)


def test_pyproject_version_matches_package():
    import tomllib
    from pathlib import Path
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == rig.__version__


def test_distribution_name_and_description():
    import tomllib
    from pathlib import Path
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]
    assert project["name"] == "hil-energy-rig"
    assert project["description"] == ("Host-side spooler and executor for a hardware-in-the-loop "
                                      "energy and latency rig")


def test_uv_lock_matches_pyproject():
    # A forgotten `uv lock` after a rename or version bump leaves the old entry here.
    import tomllib
    from pathlib import Path
    root = Path(__file__).parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    lock = tomllib.loads((root / "uv.lock").read_text())
    own = [p for p in lock["package"] if p.get("source") == {"editable": "."}]
    assert [(p["name"], p["version"]) for p in own] == [(project["name"], project["version"])]


# -- rig/version.py: what `rigctl version` prints ---------------------------

def _install(tmp_path, elfs=(), stamps=None):
    inst = tmp_path / "inst"
    build = inst / "firmware" / "build"
    build.mkdir(parents=True)
    for name in elfs:
        (build / name).write_bytes(b"\x7fELF")
        if stamps and name in stamps:
            (build / (name + ".stamp")).write_text(stamps[name])
    return inst


def test_describe_without_git_or_state(tmp_path):
    from rig import version as V
    lines = V.describe(_install(tmp_path), tmp_path / "missing.toml")
    assert lines[0] == f"installed v{rig.__version__} (no git)"
    assert "newest tag: unknown (rig-version-check has not run)" in lines
    assert not any("update available" in l for l in lines)


def test_describe_lists_elfs_with_stamp_or_mtime(tmp_path):
    from rig import version as V
    inst = _install(tmp_path, ["rig_selftest-rp2350.elf", "rig_selftest-rp2040.elf"],
                    {"rig_selftest-rp2350.elf": "v0.2.0 2026-09-07T10:00:00\n"})
    lines = V.describe(inst, tmp_path / "missing.toml")
    assert "rig_selftest-rp2350.elf: v0.2.0 2026-09-07T10:00:00" in lines
    assert any(l.startswith("rig_selftest-rp2040.elf: built ") for l in lines)


def test_describe_reads_state_and_flags_newer_tag(tmp_path):
    from rig import version as V
    state = tmp_path / "state.toml"
    state.write_text('latest_tag = "v9.9.9"\nchecked = "2026-09-07T10:00:00"\n')
    lines = V.describe(_install(tmp_path), state)
    assert "newest tag on GitHub: v9.9.9 (checked 2026-09-07T10:00:00)" in lines
    assert lines[-1] == "update available: sudo rig-install"


def test_describe_same_tag_is_quiet(tmp_path):
    from rig import version as V
    state = tmp_path / "state.toml"
    state.write_text(f'latest_tag = "v{rig.__version__}"\nchecked = "2026-09-07T10:00:00"\n')
    lines = V.describe(_install(tmp_path), state)
    assert not any("update available" in l for l in lines)


def test_describe_uses_git_describe_when_present(tmp_path, monkeypatch):
    import subprocess
    from rig import version as V
    # The developer's git config must not matter (tag.gpgsign makes `git tag` want a message).
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    inst = _install(tmp_path)
    subprocess.run(["git", "init", "-q", str(inst)], check=True)
    subprocess.run(["git", "-C", str(inst), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run(["git", "-C", str(inst), "tag", "v0.0.1"], check=True)
    lines = V.describe(inst, tmp_path / "missing.toml")
    assert lines[0] == f"installed v{rig.__version__} (v0.0.1)"


def test_rigctl_version_prints_and_exits_zero(tmp_path, monkeypatch, capsys):
    from rig import ctl
    cfg = tmp_path / "rigd.toml"
    cfg.write_text(f'spool = "{tmp_path / "spool"}"\nregistry = "{tmp_path / "r.toml"}"\n'
                   f'log = "{tmp_path / "rigd.log"}"\n')
    monkeypatch.setenv("RIG_CONFIG", str(cfg))
    inst = _install(tmp_path)
    rc = ctl.main(["version", "--install-dir", str(inst), "--state", str(tmp_path / "none.toml")])
    out = capsys.readouterr().out
    assert rc == 0 and out.startswith(f"installed v{rig.__version__}")


def test_stale_state_older_than_install_is_not_an_update(tmp_path):
    """The nightly check ran before the install: its tag is older than what is
    installed. That is a stale state file, not an available update."""
    from rig import version as V
    state = tmp_path / "state.toml"
    state.write_text('latest_tag = "v0.0.1"\nchecked = "2026-09-08T00:16:23"\n')
    lines = V.describe(_install(tmp_path), state)
    assert not any("update available" in l for l in lines)
    assert any("older than the installed version" in l for l in lines)


def test_version_order_not_string_order(tmp_path):
    from rig import version as V
    assert V.newer("v0.10.0", "v0.9.9") and not V.newer("v0.9.9", "v0.10.0")
    assert not V.newer("v0.2.2", "v0.2.2")
