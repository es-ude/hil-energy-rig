"""Geraetesuche ueber USB-VID/PID.

Regel: niemals /dev/ttyACM0 hartkodieren. Debug Probe und PPK2 enumerieren
beide als CDC-ACM, die Reihenfolge haengt an der Einsteck-Reihenfolge.
"""
from __future__ import annotations

import dataclasses

import serial.tools.list_ports

# Nordic Semiconductor / Power Profiler Kit II
PPK2_VID = 0x1915
PPK2_PID = 0xC00A

# Raspberry Pi / Debug Probe (CMSIS-DAP).  Das Geraet stellt zwei Interfaces
# bereit: CMSIS-DAP (vendor, fuer openocd) und CDC-ACM (die UART-Bruecke).
PROBE_VID = 0x2E8A
PROBE_PID = 0x000C

# RP2350 im BOOTSEL-Massenspeichermodus -- taucht hier nur auf, wenn jemand
# entgegen der Rig-Regel das USB-Kabel in den Pico gesteckt hat.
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
    """Alle CDC-ACM-Ports mit VID/PID -- fuer Diagnose-Ausgaben."""
    return _all_ports()


def _match(vid: int, pid: int) -> list[Port]:
    return [p for p in _all_ports() if p.vid == vid and p.pid == pid]


def find_ppk2() -> str:
    """Serieller Port des PPK2."""
    hits = _match(PPK2_VID, PPK2_PID)
    if not hits:
        raise DeviceNotFound(
            f"Kein PPK2 (VID:PID {PPK2_VID:04x}:{PPK2_PID:04x}) gefunden. "
            "Haengt er am USB? Sichtbare Ports:\n  "
            + "\n  ".join(str(p) for p in _all_ports())
        )
    if len(hits) > 1:
        raise DeviceNotFound(
            "Mehr als ein PPK2 gefunden -- bitte per Seriennummer waehlen:\n  "
            + "\n  ".join(str(p) for p in hits)
        )
    return hits[0].device


def find_probe_uart() -> str:
    """CDC-ACM-Port der Debug-Probe-UART-Bruecke (GP0/GP1 des DUT)."""
    hits = _match(PROBE_VID, PROBE_PID)
    if not hits:
        raise DeviceNotFound(
            f"Keine Debug Probe (VID:PID {PROBE_VID:04x}:{PROBE_PID:04x}) "
            "gefunden. Sichtbare Ports:\n  "
            + "\n  ".join(str(p) for p in _all_ports())
        )
    # Die Probe kann mehrere CDC-Funktionen anmelden.  Der UART-Bridge-Port
    # traegt "CDC" im Interface-String; sonst nehmen wir den einzigen Treffer.
    cdc = [p for p in hits if p.interface and "cdc" in p.interface.lower()]
    chosen = cdc or hits
    if len(chosen) > 1:
        raise DeviceNotFound(
            "Mehrdeutige Probe-Ports -- bitte manuell waehlen:\n  "
            + "\n  ".join(str(p) for p in chosen)
        )
    return chosen[0].device


def warn_if_pico_usb_connected() -> str | None:
    """Rig-Regel 2: die USB-Buchse des Pico bleibt leer (Backpowering!)."""
    if _match(RP2350_BOOTSEL_VID, RP2350_BOOTSEL_PID):
        return (
            "WARNUNG: Ein RP2350 im BOOTSEL-Modus haengt am USB. Die USB-Buchse "
            "des Pico MUSS leer bleiben -- sonst speist USB 5V zurueck und die "
            "PPK2-Messung ist wertlos. Kabel abziehen."
        )
    return None
