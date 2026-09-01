# odt-energy-rig

Host-Seite des Hardware-in-the-Loop-Rigs fuer Energie-/Latenzmessungen am
C-Framework OnDeviceTraining (on-device Training auf MCUs).

Zielgroessen: mJ pro Trainingsstep (FLOAT32 vs. SYM_INT32), Phasen-Split
Forward/Backward/Optimizer, Zyklen pro Step.

Die Benchmark-Firmware kommt aus es-ude/OnDeviceTraining#419 und ist hier
NICHT enthalten. `firmware/` enthaelt nur eine Selbsttest-Firmware, die die
vier Rig-Kanaele validiert.

## Aufbau

Siehe `WIRING.md`. Kurzform:

    PC --USB-- Debug Probe --SWD+UART-- Pico 2 <--3V3(Pin 36)-- PPK2 --USB-- PC

Die USB-Buchse des Pico bleibt leer.

## Skripte

| Datei              | Zweck |
|--------------------|-------|
| `smoke_ppk2.py`    | PPK2-Smoke-Test; Ausgang bleibt aus, ausser mit `--power-on`. `--logic` wertet D0..D7 aus. |
| `flash.py`         | `.elf` per openocd/CMSIS-DAP ueber die Probe flashen |
| `uart_collect.py`  | UART-Zeilen von der Probe-Bruecke einsammeln, toleranter Parser |
| `measure.py`       | Geruest der eigentlichen Messkampagne (siehe TODO(#419) im Code) |
| `rig/`             | gemeinsame Module: Geraetesuche per VID/PID, PPK2-Wrapper, Logging |

Logs und CSVs landen mit Zeitstempel in `logs/`.

## Konventionen

* Python ausschliesslich ueber `uv` (`uv run python <skript>.py`).
* Serielle Geraete werden ueber USB-VID/PID gesucht, nie ueber `ttyACM0`:
  Probe (`2e8a:000c`) und PPK2 (`1915:c00a`) enumerieren beide als CDC-ACM.
* Der PPK2-Ausgang startet immer aus; `Ppk2Rig` schaltet ihn auf jedem
  Exit-Pfad wieder ab.

## Firmware bauen

    cd firmware
    cmake -S . -B build -G Ninja -DPICO_SDK_PATH=/home/leo/work/pico-sdk
    cmake --build build
    # -> build/rig_selftest.elf

## Toolchain auf diesem Host

| Werkzeug | Version / Ort |
|----------|---------------|
| openocd  | 0.12.0+dev-gacff23f (Fork raspberrypi/openocd, Branch `rpi-common`), gebaut nach `~/.local/opt/openocd`, Symlink in `~/.local/bin` |
| arm-none-eabi-gcc | 10.3.1 (Ubuntu-Paket) -- reicht fuer Cortex-M33 / FPv5-SP-D16 |
| pico-sdk | 2.3.0 unter `~/work/pico-sdk` |
| uv       | 0.5.20 |
| nRF Connect for Desktop | 5.4.0 AppImage unter `~/.local/opt`, Start via `nrfconnect` |

Ubuntus openocd-Paket (0.11) bringt **kein** `target/rp2350.cfg` mit, das
Upstream-0.12.0 ebenfalls nicht -- deshalb der Raspberry-Pi-Fork. Der Build
brauchte `--enable-internal-jimtcl` (jimtcl kommt als Submodul mit) und
`git submodule update --init --recursive`.

Gegenprobe, dass die Configs gefunden werden:

    $ openocd -c "puts [find target/rp2350.cfg]; shutdown"
    /home/leo/.local/opt/openocd/bin/../share/openocd/scripts/target/rp2350.cfg

## Validierung des Rigs (2026-09-01, DUT: Pico 1 / RP2040)

Alle Gates aus der Inbetriebnahme sind durchlaufen. Kernzahlen:

| Groesse | Wert |
|---------|------|
| Samplerate | 100 kSa/s (10 us), Ausbeute 96,7 % im Sammelfenster |
| Marker D0 | 50,3 % High-Anteil, 10 Hz, 30 vollstaendige Fenster in 3 s |
| Fensterdauer | median 50,34 ms, Streuung 0,000 ms |
| **Marker-zu-Strom-Versatz** | **+30 us** (3 Samples) -- Halbwert des Stromanstiegs relativ zur D0-Flanke |
| Strom D0 high / low | 26302 uA / 23925 uA |
| Energie je Fenster | median 4,52 mJ |

Zwei Befunde, die das Messdesign betreffen:

**1. Stromschwellen taugen nicht zur Phasentrennung.** Der Kontrast zwischen
Rechnen und Warten betraegt auf dem RP2040 nur rund 10 %, weil bei `sleep_ms()`
zwar der Kern haelt, aber alle Takte weiterlaufen. Ein ungeglaetteter
Schwellwert auf dem Rohstrom findet 6953 Hz -- reines Rauschen. Die
Phasenzuordnung MUSS ueber die Marker-GPIOs laufen.

**2. Fremdverbraucher erscheinen als bimodale Energie, nicht als Streuung.**
Die Onboard-LED des Selbsttests zieht 2,63 mA und verschiebt die Energie je
Fenster um 10,5 % (4,52 mJ gegen 4,09 mJ), in Bloecken von 10 Fenstern
entsprechend ihrem 1-Hz-Takt. Wer nur Mittelwert und Standardabweichung
anschaut, haelt das faelschlich fuer Rauschen. Fuer #419: Peripherie waehrend
der Messfenster konstant halten.
