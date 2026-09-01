#!/usr/bin/env python3
"""GERUEST fuer die Energie-/Latenzmessung am OnDeviceTraining-Framework.

STATUS: Geruest.  Die mit TODO(#419) markierten Stellen haengen an der
Benchmark-Firmware aus es-ude/OnDeviceTraining#419 und werden erst festgelegt,
wenn deren Marker- und UART-Protokoll steht.  Hier wird bewusst KEIN finales
CSV-Format erfunden.

Ablauf pro Messpunkt (z.B. dtype=FLOAT32 vs. SYM_INT32):

    flash(elf)                      einmal pro Messpunkt
    for rep in range(repeats):      >= 10 Wiederholungen
        PPK2: 3,3 V an + Sampling
        UART parallel einsammeln
        Marker-Flanken auf D0.. suchen
        E_fenster = 3,3 V * integral(I dt) zwischen den Flanken
        E_step    = E_fenster / N          <- N identische Steps amortisieren
                                              Marker-Jitter und Sample-Verluste
        -> eine CSV-Rohzeile
    Aggregat ueber alle reps (Median/IQR) -> darauf, und NUR darauf, wird
    verglichen.  Einzelne Wiederholungen sind Diagnose, keine Evidenz.

Messgroessen-Ziel: mJ pro Trainingsstep, Phasen-Split Forward/Backward/
Optimizer, Zyklen pro Step (DWT-CYCCNT, kommt ueber UART).
"""
from __future__ import annotations

import argparse
import csv
import dataclasses
import pathlib
import statistics
import sys
import threading
import time

import numpy as np

import flash as flash_mod
import uart_collect
from rig import devices, ppk2
from rig.logging_setup import LOG_DIR, setup, stamp

VDD_V = 3.3

# --- Marker-Belegung ---------------------------------------------------------
# Firmware-Seite: Marker-GPIOs ab GP2, verdrahtet auf den PPK2-Logic-Port ab D0.
# GP2 -> D0 ist das Fenster-Marker-Signal des Smoke-Tests.  Welche weiteren
# Marker die #419-Firmware fuer den Phasen-Split (Forward/Backward/Optimizer)
# ausgibt und ob sie als Pegel oder als Pulsfolge kodiert werden, ist offen.
MARKER_WINDOW_CH = 0          # D0 <- GP2
# Eine Leitung je Phase, bewusst keine Binaerkodierung: bei einem 2-Bit-Code
# wechseln am Uebergang 01->10 beide Bits, und die Firmware kann sie nicht in
# derselben Instruktion setzen. Bei 10 us Raster liest der PPK2 dann
# irgendwann den Zwischenzustand als Phantomphase.
MARKER_PHASE_CHS = {"forward": 1, "backward": 2, "optimizer": 3}
# TODO(#419): Diese Zuordnung gegen die Benchmark-Firmware abgleichen. Der
# Selbsttest belegt, dass der Host-Pfad sie korrekt aufloest.


@dataclasses.dataclass
class Point:
    """Ein Messpunkt: eine Firmware-Variante, die mehrfach vermessen wird."""
    name: str                 # z.B. "float32" / "sym_int32"
    elf: pathlib.Path
    steps_per_window: int     # N -- identische Trainingsschritte je Marker-Fenster


@dataclasses.dataclass
class Rep:
    """Ergebnis einer Wiederholung."""
    point: str
    rep: int
    windows: int
    steps_per_window: int
    e_window_mJ: float
    e_step_mJ: float
    t_window_s: float
    i_mean_uA: float
    samples: int
    sample_yield: float
    uart_keys: str
    note: str
    # Energie und Dauer je Trainingsphase; wird beim Schreiben flachgeklopft.
    phases: dict = dataclasses.field(default_factory=dict, repr=False)


def csv_fieldnames() -> list[str]:
    base = [f.name for f in dataclasses.fields(Rep) if f.name != "phases"]
    for ph in MARKER_PHASE_CHS:
        base += [f"{ph}_n", f"{ph}_t_us", f"{ph}_e_uJ", f"{ph}_i_uA"]
    return base


def csv_row(r: "Rep") -> dict:
    row = {k: v for k, v in dataclasses.asdict(r).items() if k != "phases"}
    for ph in MARKER_PHASE_CHS:
        d = r.phases.get(ph, {})
        row[f"{ph}_n"]    = d.get("n", 0)
        row[f"{ph}_t_us"] = round(d.get("t_each_s", float("nan")) * 1e6, 2)
        row[f"{ph}_e_uJ"] = round(d.get("e_each_mJ", float("nan")) * 1e3, 4)
        row[f"{ph}_i_uA"] = round(d.get("i_mean_uA", float("nan")), 1)
    return row


def find_windows(bits: np.ndarray, ch: int) -> list[tuple[int, int]]:
    """(start, ende)-Indexpaare der High-Phasen des Markerkanals.

    Angeschnittene Fenster am Anfang/Ende des Puffers werden verworfen -- fuer
    die haetten wir kein vollstaendiges Integral.
    """
    c = ppk2.channel(bits, ch)
    rise, fall = ppk2.edges(c)
    out = []
    for r in rise:
        nxt = fall[fall > r]
        if len(nxt):
            out.append((int(r), int(nxt[0])))
    return out


def phase_intervals(bits: np.ndarray, ch: int,
                    lo: int, hi: int) -> list[tuple[int, int]]:
    """High-Intervalle des Kanals `ch` innerhalb des Fensters [lo, hi).

    Wie find_windows werden angeschnittene Intervalle verworfen -- fuer die
    gibt es kein vollstaendiges Integral.
    """
    c = ppk2.channel(bits[lo:hi], ch)
    rise, fall = ppk2.edges(c)
    out = []
    for r in rise:
        nxt = fall[fall > r]
        if len(nxt):
            out.append((lo + int(r), lo + int(nxt[0])))
    return out


def phase_energies(cur: np.ndarray, bits: np.ndarray,
                   window: tuple[int, int],
                   phases: dict[str, int] = None) -> dict[str, dict]:
    """Energie und Dauer je Trainingsphase innerhalb eines Messfensters.

    Liefert je Phase die Summe ueber alle Vorkommen im Fenster sowie die
    Anzahl -- letztere ist das N, ueber das amortisiert wird.
    """
    phases = phases if phases is not None else MARKER_PHASE_CHS
    lo, hi = window
    out = {}
    for name, ch in phases.items():
        iv = phase_intervals(bits, ch, lo, hi)
        e = [ppk2.energy_mJ(cur[a:b], VDD_V) for a, b in iv]
        t = [(b - a) * ppk2.DT_S for a, b in iv]
        out[name] = {
            "n": len(iv),
            "e_total_mJ": float(sum(e)),
            "e_each_mJ": float(np.median(e)) if e else float("nan"),
            "t_each_s": float(np.median(t)) if t else float("nan"),
            "i_mean_uA": float(np.mean([cur[a:b].mean() for a, b in iv]))
                          if iv else float("nan"),
        }
    return out


def measure_rep(rig: ppk2.Ppk2Rig, uart_port: str, baud: int, seconds: float,
                point: Point, rep: int, log) -> Rep:
    """Eine Wiederholung: gleichzeitig Strom+Logic und UART einsammeln."""
    uart_lines: list[str] = []

    def _uart() -> None:
        try:
            # on_ready leer: die Versorgung laeuft in dieser Phase schon,
            # der Aufruf raeumt aber die Altlast aus dem CDC-Puffer der Probe.
            uart_lines.extend(
                uart_collect.read_lines(uart_port, baud, seconds, log))
        except Exception as e:                     # UART darf die Messung nicht killen
            log.warning("UART-Thread: %s", e)

    t = threading.Thread(target=_uart, daemon=True)
    rig.start()
    t.start()
    cur, bits = rig.collect(seconds)
    t.join(timeout=seconds + 2)
    rig.stop()

    expect = int(seconds * ppk2.SAMPLE_RATE_HZ)
    yield_pct = 100.0 * len(cur) / max(expect, 1)

    parsed, rest = uart_collect.parse_tolerant(uart_lines)
    keys = "|".join(sorted({p["key"] for p in parsed}))
    if rest:
        log.info("rep %d: %d UART-Zeilen nicht zerlegbar (toleriert)",
                 rep, len(rest))
    # TODO(#419): CYCCNT-Werte und Phasengrenzen aus `parsed` ziehen, sobald
    # das Firmware-Protokoll steht, und gegen die Marker-Flanken plausibilisieren.

    wins = find_windows(bits, MARKER_WINDOW_CH)
    if not wins:
        return Rep(point.name, rep, 0, point.steps_per_window,
                   float("nan"), float("nan"), float("nan"),
                   float(np.mean(cur)) if len(cur) else float("nan"),
                   len(cur), yield_pct, keys,
                   f"keine Marker-Flanke auf D{MARKER_WINDOW_CH}")

    e_windows = [ppk2.energy_mJ(cur[a:b], VDD_V) for a, b in wins]
    t_windows = [(b - a) * ppk2.DT_S for a, b in wins]
    e_win = float(statistics.median(e_windows))

    # Phasen ueber alle Fenster der Wiederholung: Median je Vorkommen, nicht
    # Summe -- am Fensterrand angeschnittene Vorkommen fehlen sonst.
    per_phase: dict[str, dict] = {}
    for ph in MARKER_PHASE_CHS:
        acc = [phase_energies(cur, bits, w)[ph] for w in wins]
        good = [a for a in acc if a["n"]]
        per_phase[ph] = {
            "n": int(statistics.median([a["n"] for a in acc])) if acc else 0,
            "t_each_s": float(statistics.median([a["t_each_s"] for a in good]))
                        if good else float("nan"),
            "e_each_mJ": float(statistics.median([a["e_each_mJ"] for a in good]))
                         if good else float("nan"),
            "i_mean_uA": float(statistics.median([a["i_mean_uA"] for a in good]))
                         if good else float("nan"),
        }

    return Rep(
        point=point.name, rep=rep, windows=len(wins),
        steps_per_window=point.steps_per_window,
        e_window_mJ=e_win,
        e_step_mJ=e_win / point.steps_per_window,
        t_window_s=float(statistics.median(t_windows)),
        i_mean_uA=float(np.mean(cur)),
        samples=len(cur), sample_yield=yield_pct,
        uart_keys=keys, note="", phases=per_phase,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--point", action="append", required=True,
                    metavar="NAME=ELF:N",
                    help="Messpunkt, z.B. float32=build/bench_f32.elf:100 "
                         "(N = identische Steps je Marker-Fenster)")
    ap.add_argument("--repeats", type=int, default=10,
                    help="Wiederholungen je Messpunkt (>= 10 empfohlen)")
    ap.add_argument("--seconds", type=float, default=3.0,
                    help="Messfensterlaenge je Wiederholung")
    ap.add_argument("--baud", type=int, default=uart_collect.DEFAULT_BAUD)
    ap.add_argument("--settle", type=float, default=1.0,
                    help="Anlaufzeit des DUT nach dem Einschalten, bevor "
                         "openocd verbindet")
    ap.add_argument("--no-flash", action="store_true",
                    help="Firmware nicht neu flashen (Debug)")
    ap.add_argument("--yes-power-on", action="store_true", required=True,
                    help="Regel 1: 3,3 V nur mit ausdruecklicher Freigabe")
    args = ap.parse_args()

    log, _ = setup("measure")

    if args.repeats < 10:
        log.warning("Nur %d Wiederholungen -- das Aggregat wird duenn.",
                    args.repeats)

    points: list[Point] = []
    for spec in args.point:
        name, _, tail = spec.partition("=")
        elf, _, n = tail.rpartition(":")
        points.append(Point(name, pathlib.Path(elf), int(n)))

    warn = devices.warn_if_pico_usb_connected()
    if warn:
        log.error(warn)
        return 2

    uart_port = devices.find_probe_uart()
    out = LOG_DIR / f"{stamp()}_measure.csv"
    # PROVISORISCHES Schema.  Das endgueltige CSV-Layout legt die #419-Firmware
    # fest (Phasen-Split, CYCCNT-Spalten).  Hier stehen nur die Groessen, die
    # heute schon eindeutig definiert sind.
    fields = csv_fieldnames()

    with ppk2.Ppk2Rig(vdd_mv=int(VDD_V * 1000)) as rig, \
            out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        rows: list[Rep] = []

        for pt in points:
            log.info("=== Messpunkt %s (%s, N=%d) ===",
                     pt.name, pt.elf, pt.steps_per_window)

            if not args.no_flash:
                rig.power_on()          # SWD braucht Versorgung
                time.sleep(args.settle) # ohne Anlaufzeit: "multidrop"-Fehler
                rc = flash_mod.subprocess.run(
                    flash_mod.build_cmd(pt.elf.resolve(),
                                        flash_mod.DEFAULT_ADAPTER_KHZ, True, True,
                                        flash_mod.detect_target(
                                            flash_mod.DEFAULT_ADAPTER_KHZ, log)),
                    capture_output=True, text=True)
                if rc.returncode != 0:
                    log.error("Flash fehlgeschlagen fuer %s:\n%s",
                              pt.name, rc.stderr)
                    rig.power_off()
                    continue
                log.info("geflasht: %s", pt.elf)
            else:
                rig.power_on()

            # Einschwingen: das erste Fenster nach dem Einschalten enthaelt
            # noch den Bootvorgang und hat dadurch weniger Marker-Fenster.
            rig.start()
            rig.collect(min(1.0, args.seconds))
            rig.stop()

            for rep in range(args.repeats):
                r = measure_rep(rig, uart_port, args.baud, args.seconds,
                                pt, rep, log)
                rows.append(r)
                w.writerow(csv_row(r))
                fh.flush()
                log.info("rep %2d: %d Fenster, E_step=%.4f mJ, "
                         "I_mean=%.1f uA, Ausbeute %.1f %%",
                         rep, r.windows, r.e_step_mJ, r.i_mean_uA,
                         r.sample_yield)

            rig.power_off()

        # --- Aggregat: nur hierauf wird verglichen -------------------------
        log.info("=== Aggregat (Median / IQR ueber die Wiederholungen) ===")
        for pt in points:
            vals = [r.e_step_mJ for r in rows
                    if r.point == pt.name and np.isfinite(r.e_step_mJ)]
            if not vals:
                log.warning("%-12s keine gueltigen Wiederholungen", pt.name)
                continue
            q1, q3 = np.percentile(vals, [25, 75])
            med = statistics.median(vals)
            log.info("%-12s n=%2d  E_step median=%.4f mJ  IQR=[%.4f, %.4f]  "
                     "Streuung %.2f %%", pt.name, len(vals), med, q1, q3,
                     100.0 * float(np.std(vals)) / med if med else float("nan"))
            for ph in MARKER_PHASE_CHS:
                ev = [r.phases.get(ph, {}).get("e_each_mJ", float("nan"))
                      for r in rows if r.point == pt.name]
                ev = [v for v in ev if np.isfinite(v)]
                tv = [r.phases.get(ph, {}).get("t_each_s", float("nan"))
                      for r in rows if r.point == pt.name]
                tv = [v for v in tv if np.isfinite(v)]
                if ev:
                    log.info("    %-10s %8.3f uJ  +-%.2f %%   %7.1f us",
                             ph, statistics.median(ev) * 1e3,
                             100.0 * float(np.std(ev)) / statistics.median(ev),
                             statistics.median(tv) * 1e6 if tv else float("nan"))

    log.info("CSV: %s", out)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except devices.DeviceNotFound as e:
        print(f"\nGeraet nicht gefunden:\n{e}\n", file=sys.stderr)
        sys.exit(3)
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        sys.exit(130)
