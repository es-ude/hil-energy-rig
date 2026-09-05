"""Duenner Wrapper um ppk2-api mit den Sicherheitsregeln dieses Rigs.

Regel 1: Der PPK2-Ausgang startet IMMER aus und wird nur explizit
eingeschaltet; der Context-Manager schaltet ihn auf jedem Pfad wieder ab.
"""
from __future__ import annotations

import contextlib
import logging
import time

import numpy as np
from ppk2_api.ppk2_api import PPK2_MP

from . import devices
from .analysis import DT_S, SAMPLE_RATE_HZ, channel, edges, energy_mJ  # noqa: F401  (re-exported for drift.py / smoke_ppk2.py)

log = logging.getLogger(__name__)


class _PPK2(PPK2_MP):
    """PPK2_MP ohne Destruktor.

    PPK2_MP.__del__ ruft stop_measuring() auf, was auf den seriellen Port
    schreibt. Laeuft der Destruktor nach unserem close(), schreibt er auf einen
    geschlossenen Port und die Bibliothek loggt einen Fehler auf den
    root-Logger. In einem Messrig ist so eine Meldung schaedlich: sie sieht aus
    wie ein echter Fehler und kann einen verdecken. Der Abbau gehoert
    vollstaendig in Ppk2Rig.close(), das ihn deterministisch und in der
    richtigen Reihenfolge macht.
    """

    def __del__(self):
        pass


class Ppk2Rig:
    """Source-Meter-Betrieb mit garantiert abgeschaltetem Ausgang beim Start."""

    def __init__(self, port: str | None = None, vdd_mv: int = 3300):
        self.port = port or devices.find_ppk2()
        self.vdd_mv = vdd_mv
        self.dev: PPK2_MP | None = None
        self._output_on = False

    # -- Lebenszyklus ----------------------------------------------------

    def open(self) -> "Ppk2Rig":
        self.dev = _PPK2(self.port, timeout=1, write_timeout=1, exclusive=True)
        try:
            self._drain()
            # Regel 1 zuerst: das DUT kann aus einer abgebrochenen Sitzung noch
            # versorgt sein. Alles danach (Kalibrierdaten!) darf scheitern, ohne
            # dass es angeschaltet bleibt.
            self.dev.toggle_DUT_power("OFF")
            self._output_on = False
            self._read_modifiers()            # Kalibrierdaten aus dem Geraet holen
            self.dev.use_source_meter()       # Topologie-Entscheidung: Source Meter
            self.dev.toggle_DUT_power("OFF")  # Regel 1: nach dem Topologiewechsel erneut
            self._output_on = False
            self.dev.set_source_voltage(self.vdd_mv)
        except BaseException:                 # auch KeyboardInterrupt: kein offener Port,
            self.close()                      # kein versorgtes DUT, kein __exit__ noetig
            raise
        return self

    def _drain(self) -> None:
        """Geraet anhalten und den seriellen Puffer leerraeumen.

        Bricht eine Sitzung ab, ohne stop_measuring() erreicht zu haben,
        streamt der PPK2 weiter Messwerte. Die naechste Sitzung liest diese
        Binaerbytes dann als Metadaten und stirbt an einem UnicodeDecodeError.
        Deshalb: erst stoppen, dann alles wegwerfen, was noch unterwegs ist.
        """
        with contextlib.suppress(Exception):
            PPK2_MP.stop_measuring(self.dev)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            n = self.dev.ser.in_waiting
            if not n:
                break
            self.dev.ser.read(n)
            time.sleep(0.05)
        with contextlib.suppress(Exception):
            self.dev.ser.reset_input_buffer()

    def _read_modifiers(self, attempts: int = 3) -> None:
        """Kalibrierdaten lesen, mit erneutem Leerraeumen bei Muell im Puffer."""
        last = None
        for i in range(attempts):
            try:
                if self.dev.get_modifiers():
                    return
                last = RuntimeError("get_modifiers() lieferte nichts")
            except (UnicodeDecodeError, ValueError) as e:
                last = e
            self._drain()
            time.sleep(0.2)
        raise RuntimeError(
            f"Kalibrierdaten des PPK2 auf {self.port} nicht lesbar "
            f"(nach {attempts} Versuchen): {last}")

    def close(self) -> None:
        if self.dev is None:
            return
        # Reihenfolge zaehlt: erst das Sampling anhalten (beendet den
        # Hintergrund-Thread), dann den Ausgang abschalten, dann den Port zu.
        with contextlib.suppress(Exception):
            self.dev.stop_measuring()
        try:
            self.dev.toggle_DUT_power("OFF")
        except Exception as e:                # noqa: BLE001 - Abbau laeuft weiter,
            # aber lautlos darf das nicht sein: beim handgestarteten rig-run merkt
            # sonst niemand, dass das DUT versorgt bleibt. _output_on bleibt stehen.
            log.warning("PPK2 output OFF failed: %s -- DUT may still be powered", e)
        else:
            self._output_on = False
        with contextlib.suppress(Exception):
            self.dev.ser.close()
        self.dev = None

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

    def collect(self, seconds: float,
                grace_s: float = 1.0) -> tuple[np.ndarray, np.ndarray]:
        """Sammelt `seconds` Messzeit und liefert (strom_uA, digital_bits).

        Gezaehlt wird in Samples, nicht nach Wanduhr. PPK2_MP gibt die Daten
        ueber einen Hintergrund-Thread in Bloecken von buffer_chunk_seconds
        heraus (Default 0,1 s). Ein Abbruch nach Wanduhr verliert deshalb
        systematisch den letzten, noch nicht uebergebenen Block -- bei 3 s
        Fenster exakt die beobachteten 3,3 Prozent Fehlbetrag.

        `grace_s` begrenzt die Wartezeit, falls das Geraet wirklich Samples
        verliert; dann kommt eben ein kuerzeres Array zurueck, statt dass der
        Aufruf haengt.

        digital_bits ist ein uint8-Array; Bit n entspricht PPK2-Logic-Kanal Dn.
        Beide Arrays sind gleich lang und aequidistant mit DT_S.
        """
        target = int(round(seconds * SAMPLE_RATE_HZ))
        cur: list[float] = []
        bits: list[int] = []
        deadline = time.monotonic() + seconds + grace_s
        while len(cur) < target and time.monotonic() < deadline:
            buf = self.dev.get_data()
            if buf:
                s, d = self.dev.get_samples(buf)
                cur.extend(s)
                bits.extend(d)
            else:
                time.sleep(0.002)
        # Auf die angeforderte Fensterlaenge kuerzen: der letzte Block laeuft
        # in der Regel darueber hinaus, und ein exaktes Fenster ist fuer die
        # Integrale sauberer als ein zufaellig langes.
        return (np.asarray(cur[:target], dtype=float),
                np.asarray(bits[:target], dtype=np.uint8))
