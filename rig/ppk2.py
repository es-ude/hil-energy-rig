"""Duenner Wrapper um ppk2-api mit den Sicherheitsregeln dieses Rigs.

Regel 1: Der PPK2-Ausgang startet IMMER aus und wird nur explizit
eingeschaltet; der Context-Manager schaltet ihn auf jedem Pfad wieder ab.

Sampling (Spec §6, §7.1): ein eigener Fetch-Thread liest roh mit
PPK2_API.get_data() und stempelt jeden nicht-leeren Read sofort mit
time.monotonic(); poll() dekodiert im aufrufenden Thread. PPK_Fetch aus
PPK2_MP wird bewusst NICHT benutzt: er gibt Daten nur in 0,1-s-Bloecken
ohne Zeitstempel heraus und verwirft still alles, was aelter als 10 s ist.
"""
from __future__ import annotations

import contextlib
import logging
import queue
import threading
import time

import numpy as np
from ppk2_api.ppk2_api import PPK2_API, PPK2_MP

from . import devices
from .backends import Block, MeterError
from .signals import DT_S, SAMPLE_RATE_HZ, channel, edges, energy_mJ  # noqa: F401  (re-exported for drift.py / smoke_ppk2.py)

log = logging.getLogger(__name__)

SAMPLE_BYTES = 4          # ein PPK2-Sample: 32 Bit little endian (ADC, Range, Logic)
FETCH_IDLE_S = 0.001      # Pause des Fetch-Threads nach einem leeren Read
JOIN_S = 2.0              # Obergrenze fuer das Beenden des Fetch-Threads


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
        # Fetch-Thread (start() .. stop()): er liest nur Bytes; Dekodieren,
        # Ausrichten und Zaehlen passieren in poll() im Thread des Aufrufers.
        self._q: queue.Queue[tuple[float, bytes]] = queue.Queue()
        self._quit = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None
        self._carry = b""                 # angefangenes Sample aus dem letzten Read
        self._n_total = 0                 # dekodierte Samples seit start()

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
        # Reihenfolge zaehlt: erst den eigenen Fetch-Thread beenden (er liest
        # sonst vom gleich geschlossenen Port) und das Sampling anhalten, dann
        # den Ausgang abschalten, dann den Port zu.
        self._stop_fetch()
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
        """Sampling starten und den eigenen Fetch-Thread anwerfen.

        Bewusst PPK2_API.start_measuring (schreibt nur AVERAGE_START), nicht
        PPK2_MP.start_measuring: das startete PPK_Fetch, der mit unserem
        Thread um denselben Port konkurriert. n_total zaehlt ab hier von 0.
        """
        if self._thread is not None:
            raise RuntimeError("PPK2 sampling already started")
        with contextlib.suppress(Exception):
            self.dev.ser.reset_input_buffer()     # Reste einer frueheren Messung
        self._reset_stream()
        PPK2_API.start_measuring(self.dev)
        self._quit = threading.Event()
        self._thread = threading.Thread(
            target=self._fetch, args=(self.dev, self._q, self._quit),
            name="ppk2-fetch", daemon=True)
        self._thread.start()

    def _fetch(self, dev: PPK2_API, q: queue.Queue, quit_evt: threading.Event) -> None:
        """Fetch-Thread: rohe Reads, gestempelt direkt nach dem Read.

        Die Queue ist unbegrenzt: der Verbraucher pollt alle 20 ms, ein
        Stillstand wird dort erkannt (Spec §5.1). Leere Reads landen nie in
        der Queue. Eine Exception (Port weg, USB getrennt) wird gemerkt und
        von poll() als MeterError gemeldet.
        """
        try:
            while not quit_evt.is_set():
                buf = PPK2_API.get_data(dev)          # ser.read(in_waiting), blockiert nicht
                if buf:
                    q.put((time.monotonic(), buf))
                else:
                    time.sleep(FETCH_IDLE_S)
        except BaseException as e:                    # noqa: BLE001 - poll() meldet ihn
            self._error = e

    def poll(self) -> list[Block]:
        """Alles seit dem letzten Aufruf Gelesene, dekodiert; blockiert nicht.

        Ein Block je rohem Read. Ist der Fetch-Thread gestorben, kommen erst
        die Daten, die er vorher noch gelesen hat; der naechste Aufruf ohne
        neue Daten wirft MeterError. Ohne laufende Messung: [].
        """
        # Den Fehler VOR dem Leeren lesen: was der Thread vor dem Fehler
        # gelesen hat, steckt dann sicher schon in der Queue.
        err = self._error
        blocks: list[Block] = []
        while True:
            try:
                t_read, buf = self._q.get_nowait()
            except queue.Empty:
                break
            block = self._decode(t_read, buf)
            if block is not None:
                blocks.append(block)
        if err is not None and not blocks:
            raise MeterError(f"PPK2 fetch thread died: {err!r}") from err
        return blocks

    def _decode(self, t_read: float, buf: bytes) -> Block | None:
        """Einen Read dekodieren, nur ganze Samples.

        get_samples(b'') erfindet ein Sample aus dem leeren Puffer, und ein Rest
        unter 4 Bytes (mit dem gemerkten Rest der Bibliothek) ergibt ebenfalls
        ein falsches Sample. Deshalb bekommt get_samples nur 4-Byte-ausgerichtete,
        nicht-leere Puffer; ein angefangenes Sample wartet in _carry auf den
        naechsten Read.
        """
        data = self._carry + buf
        n = len(data) - len(data) % SAMPLE_BYTES
        self._carry = data[n:]
        if not n:
            return None
        cur, bits = self.dev.get_samples(data[:n])
        if not cur:
            return None
        self._n_total += len(cur)
        return Block(current_uA=np.asarray(cur, dtype=np.float32),
                     bits=np.asarray(bits, dtype=np.uint8),
                     t_read=t_read, n_total=self._n_total)

    def stop(self) -> None:
        """Sampling anhalten. Noch nicht abgeholte Daten werden verworfen."""
        self._stop_fetch()
        if self.dev is None:
            return
        PPK2_API.stop_measuring(self.dev)
        # Nach AVERAGE_STOP koennen noch Bytes unterwegs sein; start() raeumt
        # den Port vor der naechsten Messung ein zweites Mal leer.
        with contextlib.suppress(Exception):
            self.dev.ser.reset_input_buffer()
        self._reset_stream()

    def _stop_fetch(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._quit.set()
        thread.join(JOIN_S)
        if thread.is_alive():             # read() mit in_waiting blockiert nicht; nur zur Sicherheit
            log.warning("PPK2 fetch thread did not end within %.0f s", JOIN_S)
        self._thread = None

    def _reset_stream(self) -> None:
        """Queue, Ausrichtung, Zaehler und Fehler einer Messung verwerfen."""
        self._q = queue.Queue()
        self._carry = b""
        self._n_total = 0
        self._error = None
        # Der Dekoder der Bibliothek merkt sich ein angefangenes Sample; ein
        # Rest aus der letzten Messung verschoebe jedes folgende Sample.
        self.dev.remainder = {"sequence": b"", "len": 0}

    def collect(self, seconds: float,
                grace_s: float = 1.0) -> tuple[np.ndarray, np.ndarray]:
        """Sammelt `seconds` Messzeit und liefert (strom_uA, digital_bits).

        Setzt ein laufendes Sampling voraus (start()); fuer die Handwerkzeuge
        smoke_ppk2.py und drift.py. rig-run benutzt poll().

        Gezaehlt wird in Samples, nicht nach Wanduhr: Daten kommen in Reads
        unterschiedlicher Groesse, ein Abbruch nach Wanduhr verloere
        systematisch den noch nicht abgeholten Rest.

        `grace_s` begrenzt die Wartezeit, falls das Geraet wirklich Samples
        verliert; dann kommt eben ein kuerzeres Array zurueck, statt dass der
        Aufruf haengt.

        digital_bits ist ein uint8-Array; Bit n entspricht PPK2-Logic-Kanal Dn.
        Beide Arrays sind gleich lang und aequidistant mit DT_S.
        """
        if self._thread is None:
            raise RuntimeError("collect() needs a running measurement: call start() first")
        target = int(round(seconds * SAMPLE_RATE_HZ))
        cur: list[np.ndarray] = []
        bits: list[np.ndarray] = []
        n = 0
        deadline = time.monotonic() + seconds + grace_s
        while n < target and time.monotonic() < deadline:
            blocks = self.poll()
            for b in blocks:
                cur.append(b.current_uA)
                bits.append(b.bits)
                n += len(b.current_uA)
            if not blocks:
                time.sleep(0.002)
        if not cur:
            return np.zeros(0, dtype=float), np.zeros(0, dtype=np.uint8)
        # Auf die angeforderte Fensterlaenge kuerzen: der letzte Block laeuft
        # in der Regel darueber hinaus, und ein exaktes Fenster ist fuer die
        # Integrale sauberer als ein zufaellig langes.
        return (np.concatenate(cur)[:target].astype(float),
                np.concatenate(bits)[:target])
