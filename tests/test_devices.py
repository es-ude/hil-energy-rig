import pytest

from rig import devices as D

PPK = lambda dev, iface, ser="E0BC": D.Port(dev, D.PPK2_VID, D.PPK2_PID, ser, "PPK2", "PPK2 CDC", f"1-6:1.{iface}")
PRB = lambda dev, ser: D.Port(dev, D.PROBE_VID, D.PROBE_PID, ser, "Debug Probe", "Debug Probe CDC", "1-7:1.1")


@pytest.fixture
def bus(monkeypatch):
    ports = [PPK("/dev/ttyACM2", 3), PPK("/dev/ttyACM1", 1), PRB("/dev/ttyACM0", "E664"),
             PRB("/dev/ttyACM3", "E665"), PPK("/dev/ttyACM4", 1, ser="ZZZZ")]
    monkeypatch.setattr(D, "_all_ports", lambda: sorted(ports, key=lambda p: p.device))


def test_ppk2_by_serial_picks_lower_interface(bus):
    assert D.find_ppk2("E0BC") == "/dev/ttyACM1"
    assert D.find_ppk2("ZZZZ") == "/dev/ttyACM4"


def test_ppk2_ambiguous_without_serial(bus):
    with pytest.raises(D.DeviceNotFound, match="serial"):
        D.find_ppk2()


def test_probe_by_serial(bus):
    assert D.find_probe_uart("E665") == "/dev/ttyACM3"
    with pytest.raises(D.DeviceNotFound):
        D.find_probe_uart("NOPE")
    with pytest.raises(D.DeviceNotFound, match="serial"):
        D.find_probe_uart()            # two probes -> ambiguous


def test_probe_present_empty_serial_is_false(bus):
    # Leerstring darf nicht "irgendeine Probe" heissen -- sonst meldet health()
    # ein Rig mit unkonfigurierter Seriennummer als gesund.
    assert not D.probe_present("")


def test_presence(bus):
    assert D.probe_present("E664") and not D.probe_present("X")
    assert D.ppk2_present("ZZZZ") and not D.ppk2_present("X")
