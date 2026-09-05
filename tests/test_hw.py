import pytest

from rig import hw
from rig.hw import Ppk2Backend
from rig.registry import RigEntry


def test_ppk2_backend_shape():
    """Strukturtest ohne Hardware: der Name und die fuenf Backend-Methoden."""
    assert Ppk2Backend.name == "ppk2"
    for method in ("health", "force_off", "meter", "flasher", "uart"):
        assert callable(getattr(Ppk2Backend, method)), method


ENTRY = RigEntry(rig_id="rig-a", dut="rp2350", probe_serial="P", ppk2_serial="K",
                 wiring=1, logic_map={"D0": "window"})


class FakeRig:
    """Ppk2Rig-Ersatz: zeichnet die Reihenfolge auf, power_off kann scheitern."""

    def __init__(self, port, off_raises=False):
        self.port = port
        self.off_raises = off_raises
        self.calls = []

    def open(self):
        self.calls.append("open")
        return self

    def power_off(self):
        self.calls.append("power_off")
        if self.off_raises:
            raise OSError("write failed: device gone")

    def close(self):
        self.calls.append("close")


@pytest.fixture
def rigs(monkeypatch):
    made = []
    monkeypatch.setattr(hw.devices, "find_ppk2", lambda serial=None: f"/dev/{serial}")
    monkeypatch.setattr(hw, "Ppk2Rig", lambda port: made.append(FakeRig(port)) or made[-1])
    return made


def test_force_off_switches_off_and_closes(rigs):
    Ppk2Backend().force_off(ENTRY)
    assert rigs[0].port == "/dev/K"
    assert rigs[0].calls == ["open", "power_off", "close"]


def test_force_off_reports_a_stuck_output(rigs, monkeypatch):
    """close() schluckt ein fehlgeschlagenes OFF (der Abbau muss weiterlaufen), also
    muss der Notausschalter selbst schalten -- sonst meldet er nie einen Fehler."""
    monkeypatch.setattr(hw, "Ppk2Rig",
                        lambda port: rigs.append(FakeRig(port, off_raises=True)) or rigs[-1])
    with pytest.raises(OSError, match="device gone"):
        Ppk2Backend().force_off(ENTRY)
    assert rigs[0].calls == ["open", "power_off", "close"]     # Port trotzdem zu
