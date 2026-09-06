import rig


def test_version_is_semver():
    parts = rig.__version__.split(".")
    assert len(parts) == 3 and all(p.isdigit() for p in parts)
