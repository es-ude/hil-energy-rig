from rig.hw import Ppk2Backend


def test_ppk2_backend_shape():
    """Strukturtest ohne Hardware: der Name und die fuenf Backend-Methoden."""
    assert Ppk2Backend.name == "ppk2"
    for method in ("health", "force_off", "meter", "flasher", "uart"):
        assert callable(getattr(Ppk2Backend, method)), method
