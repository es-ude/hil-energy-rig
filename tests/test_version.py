import rig


def test_version_is_semver():
    parts = rig.__version__.split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts)


def test_pyproject_version_matches_package():
    import tomllib
    from pathlib import Path
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == rig.__version__
