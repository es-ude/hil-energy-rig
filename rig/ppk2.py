"""Duenner Wrapper um ppk2-api mit den Sicherheitsregeln dieses Rigs.

Regel 1: Der PPK2-Ausgang startet IMMER aus und wird nur explizit
eingeschaltet; der Context-Manager schaltet ihn auf jedem Pfad wieder ab.
"""
from __future__ import annotations

import contextlib
import time

import numpy as np
from ppk2_api.ppk2_api import PPK2_MP

from . import devices

SAMPLE_RATE_HZ = 100_000  # PPK2 misst fest mit 100 kSa/s -> 10 us pro Sample
DT_S = 1.0 / SAMPLE_RATE_HZ


class Ppk2Rig:
    """Source-Meter-Betrieb mit garantiert abgeschaltetem Ausgang beim Start."""

    def __init__(self, port: str | None = None, vdd_mv: int = 3300):
        self.port = port or devices.find_ppk2()
        self.vdd_mv = vdd_mv
        self.dev: PPK2_MP | None = None
        self._output_on = False

    # -- Lebenszyklus ----------------------------------------------------

    def open(self) -> "Ppk2Rig":
        self.dev = PPK2_MP(self.port, timeout=1, write_timeout=1, exclusive=True)
        self.dev.get_modifiers()          # Kalibrierdaten aus dem Geraet holen
        self.dev.use_source_meter()       # Topologie-Entscheidung: Source Meter
        self.dev.toggle_DUT_power("OFF")  # Regel 1: Ausgang aus
        self._output_on = False
        self.dev.set_source_voltage(self.vdd_mv)
        return self

    def close(self) -> None:
        if self.dev is None:
            return
        with contextlib.suppress(Exception):
            self.dev.toggle_DUT_power("OFF")
        with contextlib.suppress(Exception):
            self.dev.stop_measuring()
        with contextlib.suppress(Exception):
            self.dev.ser.close()
        self.dev = None
        self._output_on = False

    def __enter__(self) -> "Ppk2Rig":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    # -- Ausgang ---------------------------------------------------------

    @property
    def output_on(self) -> bool:
        return self._output_on

    def power_on(self) -> None:
        """NUR nach ausdruecklicher Freigabe des Nutzers aufrufen."""
        self.dev.toggle_DUT_power("ON")
        self._output_on = True

    def power_off(self) -> None:
        self.dev.toggle_DUT_power("OFF")
        self._output_on = False

    # -- Sampling --------------------------------------------------------

    def start(self) -> None:
        self.dev.start_measuring()

    def stop(self) -> None:
        self.dev.stop_measuring()

    def collect(self, seconds: float) -> tuple[np.ndarray, np.ndarray]:
        """Sammelt `seconds` lang und liefert (strom_uA, digital_bits).

        digital_bits ist ein uint8-Array; Bit n entspricht PPK2-Logic-Kanal Dn.
        Beide Arrays sind gleich lang und implizit mit DT_S aequidistant.
        """
        cur: list[float] = []
        bits: list[int] = []
        t_end = time.monotonic() + seconds
        while time.monotonic() < t_end:
            buf = self.dev.get_data()
            if buf:
                s, d = self.dev.get_samples(buf)
                cur.extend(s)
                bits.extend(d)
            else:
                time.sleep(0.005)
        return np.asarray(cur, dtype=float), np.asarray(bits, dtype=np.uint8)


def channel(bits: np.ndarray, n: int) -> np.ndarray:
    """Logic-Kanal Dn als 0/1-Array."""
    return ((bits >> n) & 1).astype(np.uint8)


def edges(chan: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Indizes der steigenden und fallenden Flanken eines 0/1-Kanals."""
    d = np.diff(chan.astype(np.int8))
    return np.flatnonzero(d > 0) + 1, np.flatnonzero(d < 0) + 1


def energy_mJ(current_uA: np.ndarray, vdd_v: float = 3.3, dt_s: float = DT_S) -> float:
    """E = V * integral(I dt) ueber das uebergebene Fenster, in mJ."""
    return float(vdd_v * np.sum(current_uA) * 1e-6 * dt_s * 1e3)
