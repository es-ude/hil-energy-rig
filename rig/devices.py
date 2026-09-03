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


def _interface_num(p: Port) -> int:
    """USB-bInterfaceNumber aus dem pyserial-location-String ("1-6.1:1.1").

    Rueckgabe 99, wenn nicht ermittelbar -- solche Ports sortieren nach hinten.
    """
    if not p.location or ":" not in p.location:
        return 99
    try:
        return int(p.location.split(":", 1)[1].split(".")[1])
    except (IndexError, ValueError):
        return 99


def find_ppk2(serial_number: str | None = None) -> str:
    """Mess-Port des PPK2.

    Der PPK2 meldet fuenf USB-Interfaces, darunter ZWEI vollstaendige
    CDC-ACM-Funktionen -- es entstehen also zwei ttyACM-Knoten mit derselben
    Seriennummer. Nur der mit der niedrigeren bInterfaceNumber ist der
    Mess-Port; der zweite antwortet nicht auf GET_META_DATA.

    Empirisch bestaetigt am 2026-09-01 (Seriennummer E0BC5A859854):
        ttyACM1 (Interface 1) -> get_modifiers() liefert den Kalibriersatz
        ttyACM2 (Interface 3) -> get_modifiers() liefert None
    """
    hits = _match(PPK2_VID, PPK2_PID)
    if serial_number:
        hits = [p for p in hits if p.serial_number == serial_number]
    if not hits:
        raise DeviceNotFound(
            f"Kein PPK2 (VID:PID {PPK2_VID:04x}:{PPK2_PID:04x}"
            + (f", Seriennummer {serial_number}" if serial_number else "")
            + ") gefunden. Haengt er am USB, ist der Schalter an, und steckt "
            "das Kabel in der Daten-Buchse? Sichtbare Ports:\n  "
            + "\n  ".join(str(p) for p in _all_ports())
        )

    serials = {p.serial_number for p in hits}
    if len(serials) > 1:
        raise DeviceNotFound(
            "Mehrere verschiedene PPK2 am Bus -- bitte serial_number angeben:\n  "
            + "\n  ".join(str(p) for p in hits)
        )
    return min(hits, key=_interface_num).device


def _probe_ports(serial_number: str | None) -> list[Port]:
    hits = _match(PROBE_VID, PROBE_PID)
    if serial_number:
        hits = [p for p in hits if p.serial_number == serial_number]
    return hits


def find_probe_uart(serial_number: str | None = None) -> str:
    """CDC-ACM-Port der Debug-Probe-UART-Bruecke (GP0/GP1 des DUT), per Seriennummer."""
    hits = _probe_ports(serial_number)
    if not hits:
        raise DeviceNotFound(
            f"Keine Debug Probe (VID:PID {PROBE_VID:04x}:{PROBE_PID:04x}"
            + (f", Seriennummer {serial_number}" if serial_number else "")
            + ") gefunden. Sichtbare Ports:\n  "
            + "\n  ".join(str(p) for p in _all_ports())
        )
    if len({p.serial_number for p in hits}) > 1:
        raise DeviceNotFound(
            "Mehrere Debug Probes am Bus -- bitte serial_number angeben:\n  "
            + "\n  ".join(str(p) for p in hits)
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


def probe_present(serial_number: str) -> bool:
    if not serial_number:      # sonst wuerde _probe_ports() gar nicht filtern
        return False
    return bool(_probe_ports(serial_number))


def ppk2_present(serial_number: str) -> bool:
    return any(p.serial_number == serial_number
               for p in _match(PPK2_VID, PPK2_PID))


def warn_if_pico_usb_connected() -> str | None:
    """Rig-Regel 2: die USB-Buchse des Pico bleibt leer (Backpowering!)."""
    if _match(RP2350_BOOTSEL_VID, RP2350_BOOTSEL_PID):
        return (
            "WARNUNG: Ein RP2350 im BOOTSEL-Modus haengt am USB. Die USB-Buchse "
            "des Pico MUSS leer bleiben -- sonst speist USB 5V zurueck und die "
            "PPK2-Messung ist wertlos. Kabel abziehen."
        )
    return None
