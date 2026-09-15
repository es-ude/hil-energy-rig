"""Real backend: PPK2 + Debug Probe, resolved by USB serial at call time."""
from __future__ import annotations

import logging

from . import devices
from .flash import OpenocdFlasher
from .ppk2 import Ppk2Rig
from .registry import RigEntry
from .uart import SerialUart


class Ppk2Backend:
    name = "ppk2"

    def health(self, entry: RigEntry) -> str | None:
        if not devices.probe_present(entry.probe_serial):
            return f"probe {entry.probe_serial} not on the bus"
        if not devices.ppk2_present(entry.ppk2_serial):
            return f"PPK2 {entry.ppk2_serial} not on the bus"
        try:
            Ppk2Rig(devices.find_ppk2(entry.ppk2_serial)).open().close()   # output stays off
        except Exception as e:                                             # noqa: BLE001
            return f"PPK2 {entry.ppk2_serial} does not respond: {e}"
        return None

    def force_off(self, entry: RigEntry) -> None:
        # Notausschalter: Fehler NICHT schlucken -- wer das hier aufruft, muss
        # erfahren, wenn das DUT versorgt bleibt (rigd loggt "force_off failed").
        # Deshalb explizit power_off(): close() schluckt ein fehlgeschlagenes OFF,
        # damit der Abbau weiterlaeuft, und koennte hier nichts melden.
        rig = Ppk2Rig(devices.find_ppk2(entry.ppk2_serial)).open()
        try:
            rig.power_off()
        finally:
            rig.close()

    def meter(self, entry: RigEntry) -> Ppk2Rig:
        return Ppk2Rig(devices.find_ppk2(entry.ppk2_serial))

    def flasher(self, entry: RigEntry) -> OpenocdFlasher:
        # Child of the job logger "rig-run": the per-target detect trail
        # ('rp2350 does not answer', 'chip detected: ...') lands in run.log.
        return OpenocdFlasher(entry.probe_serial, entry.dut,
                              log=logging.getLogger("rig-run.flash"))

    def uart(self, entry: RigEntry) -> SerialUart:
        return SerialUart(devices.find_probe_uart(entry.probe_serial))
