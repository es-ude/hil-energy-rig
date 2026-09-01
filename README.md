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
