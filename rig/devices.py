"""Device discovery via USB VID/PID.

Rule: never hard-code /dev/ttyACM0. Debug Probe and PPK2 both enumerate
as CDC-ACM; the order depends on the order they were plugged in.
"""
from __future__ import annotations

import dataclasses

import serial.tools.list_ports

# Nordic Semiconductor / Power Profiler Kit II
PPK2_VID = 0x1915
PPK2_PID = 0xC00A

# Raspberry Pi / Debug Probe (CMSIS-DAP).  The device provides two interfaces:
# CMSIS-DAP (vendor, for openocd) and CDC-ACM (the UART bridge).
PROBE_VID = 0x2E8A
PROBE_PID = 0x000C

# RP2350 in BOOTSEL mass-storage mode -- only shows up here if someone
# plugged the USB cable into the Pico against the rig rule.
RP2350_BOOTSEL_VID = 0x2E8A
RP2350_BOOTSEL_PID = 0x000F


class DeviceNotFound(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class Port:
    device: str
    vid: int
    pid: int
    serial_number: str | None
    product: str | None
    interface: str | None
    location: str | None

    def __str__(self) -> str:
        return (
            f"{self.device}  vid:pid={self.vid:04x}:{self.pid:04x}  "
            f"product={self.product!r}  iface={self.interface!r}  "
            f"serial={self.serial_number}"
        )


def _all_ports() -> list[Port]:
    out = []
    for p in serial.tools.list_ports.comports():
        if p.vid is None or p.pid is None:
            continue
        out.append(
            Port(
                device=p.device,
                vid=p.vid,
                pid=p.pid,
                serial_number=p.serial_number,
                product=p.product,
                interface=p.interface,
                location=p.location,
            )
        )
    return sorted(out, key=lambda p: p.device)


def list_ports() -> list[Port]:
    """All CDC-ACM ports with VID/PID -- for diagnostic output."""
    return _all_ports()


def _match(vid: int, pid: int) -> list[Port]:
    return [p for p in _all_ports() if p.vid == vid and p.pid == pid]


def _interface_num(p: Port) -> int:
    """USB bInterfaceNumber from the pyserial location string ("1-6.1:1.1").

    Returns 99 if it cannot be determined -- such ports sort last.
    """
    if not p.location or ":" not in p.location:
        return 99
    try:
        return int(p.location.split(":", 1)[1].split(".")[1])
    except (IndexError, ValueError):
        return 99


def find_ppk2(serial_number: str | None = None) -> str:
    """Measurement port of the PPK2.

    The PPK2 reports five USB interfaces, among them TWO complete CDC-ACM
    functions -- so two ttyACM nodes appear with the same serial number.
    Only the one with the lower bInterfaceNumber is the measurement port;
    the second does not answer GET_META_DATA.

    Confirmed empirically on 2026-09-01 (serial number E0BC5A859854):
        ttyACM1 (interface 1) -> get_modifiers() returns the calibration set
        ttyACM2 (interface 3) -> get_modifiers() returns None
    """
    hits = _match(PPK2_VID, PPK2_PID)
    if serial_number:
        hits = [p for p in hits if p.serial_number == serial_number]
    if not hits:
        raise DeviceNotFound(
            f"No PPK2 (VID:PID {PPK2_VID:04x}:{PPK2_PID:04x}"
            + (f", serial number {serial_number}" if serial_number else "")
            + ") found. Is it connected to USB, is the switch on, and is "
            "the cable in the data socket? Visible ports:\n  "
            + "\n  ".join(str(p) for p in _all_ports())
        )

    serials = {p.serial_number for p in hits}
    if len(serials) > 1:
        raise DeviceNotFound(
            "Several different PPK2s on the bus -- please specify serial_number:\n  "
            + "\n  ".join(str(p) for p in hits)
        )
    return min(hits, key=_interface_num).device


def _probe_ports(serial_number: str | None) -> list[Port]:
    hits = _match(PROBE_VID, PROBE_PID)
    if serial_number:
        hits = [p for p in hits if p.serial_number == serial_number]
    return hits


def find_probe_uart(serial_number: str | None = None) -> str:
    """CDC-ACM port of the Debug Probe UART bridge (GP0/GP1 of the DUT), by serial number."""
    hits = _probe_ports(serial_number)
    if not hits:
        raise DeviceNotFound(
            f"No Debug Probe (VID:PID {PROBE_VID:04x}:{PROBE_PID:04x}"
            + (f", serial number {serial_number}" if serial_number else "")
            + ") found. Visible ports:\n  "
            + "\n  ".join(str(p) for p in _all_ports())
        )
    if len({p.serial_number for p in hits}) > 1:
        raise DeviceNotFound(
            "Several Debug Probes on the bus -- please specify serial_number:\n  "
            + "\n  ".join(str(p) for p in hits)
        )
    # The probe may register several CDC functions.  The UART bridge port
    # carries "CDC" in its interface string; otherwise we take the only match.
    cdc = [p for p in hits if p.interface and "cdc" in p.interface.lower()]
    chosen = cdc or hits
    if len(chosen) > 1:
        raise DeviceNotFound(
            "Ambiguous probe ports -- please choose manually:\n  "
            + "\n  ".join(str(p) for p in chosen)
        )
    return chosen[0].device


def probe_present(serial_number: str) -> bool:
    if not serial_number:      # otherwise _probe_ports() would not filter at all
        return False
    return bool(_probe_ports(serial_number))


def ppk2_present(serial_number: str) -> bool:
    return any(p.serial_number == serial_number
               for p in _match(PPK2_VID, PPK2_PID))


def warn_if_pico_usb_connected() -> str | None:
    """Rig rule 2: the Pico's USB socket stays empty (backpowering!)."""
    if _match(RP2350_BOOTSEL_VID, RP2350_BOOTSEL_PID):
        return (
            "WARNING: An RP2350 in BOOTSEL mode is connected to USB. The Pico's USB "
            "socket MUST stay empty -- otherwise USB feeds 5V back and the "
            "PPK2 measurement is worthless. Unplug the cable."
        )
    return None
