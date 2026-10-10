# Beispiel-Firmwares fuer Rig-Tests

Zwei kleine Firmwares fuer die Pfade, die der Selbsttest (`rigctl selftest`)
nicht erreicht, weil er nach rund 2 s selbst `!rig,end` sendet. Beide nutzen
`rig_marker` (`firmware/rig_marker/`, `INTERFACE.md` §4) und treiben nur
`signal 0`.

| Firmware | Verhalten | Testet |
|---|---|---|
| `rig_no_end` | `rig_init`, nach 100 ms `!rig,start`, dann endlos alle 100 ms ein 10-ms-Puls auf `signal 0` (Rechenlast); nie `!rig,end` | Abbruch (`rigctl cancel`), Ende nach `max_duration_s`, lange Spannen |
| `rig_no_start` | `rig_init` (`boot`/`spec`), nie `!rig,start`; `signal 0` 10 ms high je Sekunde als Lebenszeichen | "kein Messbeginn binnen `timeout_s`", Freigabe des Rigs danach |

Fertige Binaries je DUT liegen in `bin/` (gebaut mit pico-sdk 2.3.0,
arm-none-eabi-gcc 10.3.1):

| Datei | DUT |
|---|---|
| `bin/rig_no_end-rp2040.elf`, `bin/rig_no_start-rp2040.elf` | Pico, Pico W |
| `bin/rig_no_end-rp2350.elf`, `bin/rig_no_start-rp2350.elf` | Pico 2, Pico 2 W |

## Bauen

    cmake -S examples -B examples/build/rp2040 -G Ninja -DPICO_SDK_PATH=$HOME/work/pico-sdk -DPICO_BOARD=pico
    cmake -S examples -B examples/build/rp2350 -G Ninja -DPICO_SDK_PATH=$HOME/work/pico-sdk -DPICO_BOARD=pico2
    cmake --build examples/build/rp2040 && cmake --build examples/build/rp2350
    # -> examples/build/<dut>/rig_no_end.elf, rig_no_start.elf; nach bin/<name>-<dut>.elf kopieren

## Bundles

Je Test ein Verzeichnis mit `firmware.elf` (die passende Datei aus `bin/`)
und `manifest.toml`. `config_id` muss dem Namen der Firmware entsprechen
(`spec`-Zeile). `rigctl submit` verschiebt das Bundle aus `staging/`; fuer
eine Wiederholung neu anlegen.

**Ende nach `max_duration_s`** -- erwartet `end_reason = "max_duration"`,
`duration_s` genau 3.0 (300000 Samples), 30 Pulse a 10 ms, `rigctl check`
bestanden:

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "test"
config_id = "rig_no_end"

[rig]
dut    = "rp2350"
rig_id = "rig-b"

[measurement]
max_duration_s = 3
timeout_s      = 60
```

**Abbruch** -- wie oben mit `max_duration_s = 600`; waehrend der Messung
`rigctl cancel <job-id>`. Erwartet: Job abgebrochen, `meta.toml` geschrieben,
Versorgung aus, der naechste Job auf dem Rig laeuft normal.

**Lange Spanne** -- wie oben mit `max_duration_s = 3900` (65 min, Trace rund
2 GB). Erwartet `end_reason = "max_duration"`, rund 39000 Pulse,
`|stream_gap_ms|` unter `max(20 ms, 100 ppm * Dauer)` = 390 ms, `rigctl check`
bestanden.

**Kein Messbeginn** -- `timeout_s` muss laenger sein als Settle, Flashen und
Booten (zusammen rund 3 s), sonst scheitert der Job schon dort:

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "test"
config_id = "rig_no_start"

[rig]
dut    = "rp2350"
rig_id = "rig-b"

[measurement]
max_duration_s = 10
timeout_s      = 15
```

Erwartet: Job in `failed/` mit `error = "no measurement start within
timeout_s=15 (...)"`; der naechste Job auf dem Rig laeuft normal.

## Auf Hardware geprueft (2026-10-10, v0.5.0, rig-a und rig-b)

| Test | rig-a (RP2040) | rig-b (RP2350) |
|---|---|---|
| `rig_no_start`, `timeout_s = 15` | `20261010-173511-leo-b1ca`: "no measurement start within timeout_s=15" | `20261010-173511-leo-c44b`: dito |
| `rig_no_end`, `max_duration_s = 3` (Folgejob) | `20261010-173539-leo-b3ab`: `max_duration`, 3.0 s, 30 Pulse a 10,01 ms, check bestanden | `20261010-173539-leo-4ce1`: `max_duration`, 3.0 s, 30 Pulse a 10,00 ms, check bestanden |
| `rig_no_end`, `rigctl cancel` nach ~21 s | `20261010-174208-leo-3ecc`: `end_reason = "canceled"`, Spanne endet 1,1 s nach dem Request, meta und Trace geschrieben; Folgejob `20261010-174256-leo-2389` bestanden | `20261010-174208-leo-8778`: dito; Folgejob `20261010-174256-leo-6cff` bestanden |
| `rig_no_end`, `max_duration_s = 3900` | `20261010-174316-leo-79ef`: `max_duration`, 390000000 Samples, 39000 Pulse, `stream_gap_ms` -25,1, check bestanden | `20261010-174316-leo-d51b`: dito, `stream_gap_ms` -36,6 |

Auf dem RP2040 ueberzieht der Puls um ein Sample (10 us): die Rechenlast
prueft ihre Frist nach jeder Iteration, eine Iteration kostet auf dem M0+
(Software-Float) einige Mikrosekunden.

Lange Spanne im Detail: `rig-run` brauchte ueber die 65 min gleichbleibend
rund 11 % CPU (Maximum 11,0 %) und 43 MB RSS; der Trace wuchs um 1,80 GB je
Stunde (1,95 GB fuer 3900 s); die Auswertung nach dem Ende dauerte 3 bis 4 s.
Ein abgebrochener Job wird nicht ausgewertet (kein `channels.csv`), `rigctl
check` meldet ihn als gescheitert.
