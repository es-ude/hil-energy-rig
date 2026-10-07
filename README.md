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

    PC --USB-- Debug Probe --SWD+UART-- Pico <--3V3(Pin 36)-- PPK2 --USB-- PC

Die USB-Buchse des Pico bleibt leer. Seit dem 2026-09-15 haengen vier Rigs
am Rechner, benannt in Anschlussreihenfolge: rig-a Pico (RP2040), rig-b
Pico 2 (RP2350), rig-c Pico W, rig-d Pico 2 W -- je Board eigene Probe und
eigener PPK2, GP2..GP9 an D0..D7. Zuordnung in `/srv/rig/registry/rigs.toml`.
Die W-Boards teilen sich die `dut` mit ihrem Basis-Board; wer ein bestimmtes
Board braucht, pinnt `rig_id` im Manifest.

## Skripte

| Datei              | Zweck |
|--------------------|-------|
| `smoke_ppk2.py`    | PPK2-Smoke-Test; Ausgang bleibt aus, ausser mit `--power-on`. `--logic` wertet D0..D7 aus. |
| `flash.py`         | `.elf` per openocd/CMSIS-DAP ueber die Probe flashen |
| `uart_collect.py`  | UART-Zeilen von der Probe-Bruecke einsammeln, toleranter Parser |
| `rigd` / `rigctl` / `rig-run` | Spooler, CLI und Executor -- siehe `docs/DESIGN.md`, Installation in `deploy/INSTALL.md` |
| `rig-analyze`      | Analyseprofil eines fertigen Jobs neu rechnen (solange die Traces da sind) |
| `client/rig-remote` | client for submitters: submit, wait, check and fetch jobs from your own machine — see `client/README.md` |
| `rig/`             | gemeinsame Module: Geraetesuche per VID/PID, PPK2-Wrapper, Logging |

Logs und CSVs landen mit Zeitstempel in `logs/`.

**Kern und Profile** (seit v0.3.0, Spec
`docs/superpowers/specs/2026-09-24-neutral-core-profiles-design.md`): `rig-run`
nimmt neutral auf -- Strom, alle acht Logic-Kanaele, UART -- und schreibt
`channels.csv` mit denselben Kennzahlen fuer jeden Kanal D0..D7 (Flanken,
High-Intervalle, Dauer, Energie und Strom waehrend high, Tastgrad, erste
Flanke; Schema 1). Kanalnamen aus der Firmware (`chan=D0:window|D6:dataload`)
sind dort nur Etiketten. Was die Kanaele bedeuten, rechnet danach ein
Analyseprofil aus den gespeicherten Daten: `train_steps` (Default; Fenster,
Phasen, Schritte, loss/acc -> `energy.csv`) oder `none` (nur `channels.csv`),
gewaehlt im Manifest mit `[measurement] profile = "..."`; `n_steps` braucht
nur `train_steps`.

Ergebnisse eines Jobs liegen
unter `/srv/rig/spool/done/<job-id>/results/`: `channels.csv` (immer),
`energy.csv` (Profil `train_steps`: Energie, Dauer,
Strom, Zyklen je Phase und Repeat, Schema 2), `uart.csv` (jede UART-Zeile des
Jobs mit Empfangszeit; `repeat` ist die Repeat-Nummer oder `banner`, `warmup`,
`tail`), `meta.toml`, `run.log`, `trace_<n>.npz` (rohe PPK2-Samples, nach
`trace_retention_days` geloescht). Plots aus diesen Dateien gehoeren nicht
hierher, sondern zum Benchmark (OnDeviceTraining-base-project); das Rig
haelt nur die Formate stabil: `energy.csv` und `channels.csv` tragen die Schemanummer, `uart.csv`
die Spalten `repeat,t,line`, `trace_<n>.npz` die Arrays `current_uA`
(float32, uA je Sample), `bits` (uint8, D0..D7 als Bitmaske) und `dt_s`.

## Konventionen

* Python ausschliesslich ueber `uv` (`uv run python <skript>.py`).
* Serielle Geraete werden ueber USB-VID/PID gesucht, nie ueber `ttyACM0`:
  Probe (`2e8a:000c`) und PPK2 (`1915:c00a`) enumerieren beide als CDC-ACM.
* Der PPK2-Ausgang startet immer aus; `Ppk2Rig` schaltet ihn auf jedem
  Exit-Pfad wieder ab.
* Release: Version in `pyproject.toml` und `rig/__init__.py` bumpen (ein
  Test haelt beide gleich), `uv lock`, auf `master` pushen. Der Workflow
  `.github/workflows/release.yml` laesst die Tests laufen und legt dann Tag
  `v<version>` und ein GitHub-Release an, falls der Tag noch fehlt. Das
  Base-Project pinnt diesen Tag per FetchContent.
* Deployment: `sudo rig-install` holt den neuesten Tag von GitHub nach
  `/opt/odt-energy-rig` (`sudo rig-install master` fuer einen Vorabstand).
  `rigctl version` zeigt installierte Version, Firmware-Stempel und den
  neuesten Tag; ein taeglicher Timer meldet neue Tags per Telegram, deployt
  aber nie von selbst (`deploy/INSTALL.md`, Abschnitt Versions).

## Tests

    uv run pytest -q          # ohne Hardware, inkl. FakeRig-End-to-End
    rigctl selftest rig-a     # mit Hardware: Referenzjob gegen Sollwerte, alle acht Kanaele

## Firmware bauen

    cd firmware
    cmake -S . -B build -G Ninja -DPICO_SDK_PATH=/home/leo/work/pico-sdk
    cmake --build build
    # -> build/rig_selftest.elf (PICO_BOARD=pico; -DPICO_BOARD=pico2 fuer den RP2350)
    # Handbauten laufen ueber rigctl selftest <rig> --elf <pfad>

Fuer das Deployment baut `deploy/install.sh` die Selbsttest-Firmware selbst
aus den von GitHub geholten Quellen (ein Elf je DUT); der Handbau hier ist
nur fuer die Entwicklung. Der Selbsttest prueft in einem Lauf alle acht
Kanaele: D0..D3 als Fenster/Phasen wie bisher, D4..D7 (`s4`..`s7`) steigen in
der Pause mit einem gemeinsamen Registerschreibzugriff und fallen nach
1/2/3/4 ms -- jeder Draht hat seine eigene Signatur, eine Vertauschung faellt
auf.

## rig_marker: Kanaele und UART aus der Firmware

`firmware/rig_marker/` ist die Bibliothek, mit der eine Benchmark-Firmware
an das Rig andockt (Spec `docs/superpowers/specs/2026-09-06-benchmark-firmware-design.md`).
Sie treibt die acht Kanaele D0..D7 (GPIO `pin_d0`..`pin_d0+7`, Default GP2),
sendet `boot`/`spec`/`win` und zaehlt DWT-Zyklen je Phase. Alle Kanaele laufen
ueber denselben maskierten Schreibzugriff: `rig_chan_set(ch, level)` fuer
einen, `rig_chan_put(mask, value)` fuer mehrere im selben Takt; eigene Kanaele
bekommen einen Namen ueber `cfg.chan_names[n]`. Die Selbsttest-Firmware benutzt sie selbst, `rigctl selftest`
validiert damit die Bibliothek bei jedem Lauf. Host-Backend (`cc`, stdout)
fuer Tests ohne Hardware: `tests/test_rig_marker_host.py`.

    rig_config_t cfg = RIG_CONFIG_DEFAULTS;
    cfg.name = "har_benchmark"; cfg.config_id = "har_float32";
    cfg.steps_per_window = 10; cfg.batch = 8;
    rig_init(&cfg);
    rig_window_begin();
      rig_phase_begin(RIG_FORWARD); ... rig_phase_end(RIG_FORWARD);
      ...
    rig_window_end(mean_loss);      /* oder rig_window_end_ex(mean_loss, "acc=6/8") */

    cfg.chan_names[6] = "dataload"; /* vor rig_init: D6 erscheint in channels.csv */
    rig_chan_set(6, 1); load_batch(); rig_chan_set(6, 0);

Ergebnisse: `energy.csv` (schema 2) traegt je Phase `cyc`, die DWT-Zyklen je
Vorkommen. `meta.toml` traegt je Repeat `loss_first`/`loss_last` und, wenn
die Firmware `acc=<treffer>/<n>` mitsendet, `acc_first`/`acc_last`.
`rigctl check <job-id>` prueft einen fertigen Job auf Plausibilitaet
(Vorkommen je Phase, UART-Quervergleich, Zyklen gegen Markerdauer, sinkender
loss, Energiebilanz).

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

## HAR-Benchmark, erster Lauf (2026-09-08, DUT: Pico 2 / RP2350, 150 MHz)

Firmware `har_benchmark` aus OnDeviceTraining-base-project (PR #2, Commit
3eb20f6a, ODT 09e36f9b, rig_marker v0.2.1), 64 HAR-Samples im Flash,
Batch 8, ein Optimizer-Schritt pro Fenster, 10 Repeats zu 10 s, rig v0.2.3.
Beide Jobs `rigctl check` PASSED: Vorkommen 8/8/1 je Fenster, UART gegen
Marker innerhalb 0,003 %, Zyklen gegen Markerdauer, Energiebilanz, Loss ueber
den Job sinkend (float32 1,77 -> 0,57 nach 88 Schritten; sym8 1,76 -> 1,1..1,4
nach 44 Schritten).

| Phase (Aggregat ueber 10 Repeats) | FLOAT32 | SYM@8 |
|---|---|---|
| Forward, pro Sample | 41,4 ms, 2,67 mJ, 6,21 M Zyklen | 126,5 ms, 7,88 mJ, 18,97 M |
| Backward, pro Sample | 98,3 ms, 6,12 mJ, 14,75 M | 137,0 ms, 8,46 mJ, 20,55 M |
| Optimizer, pro Schritt | 1,83 ms, 0,12 mJ, 0,27 M | 140,8 ms, 8,49 mJ, 21,12 M |
| Fenster = 1 Schritt (8 Samples) | 1,123 s, 70,6 mJ, 168,4 M | 2,251 s, 139,4 mJ, 337,7 M |
| Fenster je Repeat | 7..8 | 3..4 |

Jobs: `20260908-124234-leo-264c` (float32), `20260908-124554-leo-4c3f` (sym8),
unter `/srv/rig/spool/done/`. Beobachtungen: die Optimizer-Phase von float32
liegt mit 1,83 ms klar ueber der 500-us-Grenze der Marker; bei sym8 kostet der
Optimizer-Schritt mit Requantisierung so viel wie ein Backward-Sample. Das
sym8-Fenster ist laenger als die alte 1-s-Wache (#18) und liefert bei 10 s je
Repeat nur 3 bis 4 Fenster: fuer sym8 `seconds_per_repeat = 15` waehlen.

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

## Phasen-Split, validiert gegen Referenzwahrheit (2026-09-01, DUT: Pico 2 / RP2350)

Die Selbsttest-Firmware gibt vier Marker aus, deren Zeiten sie selbst
festlegt -- damit ist die Host-Auswertung gegen bekannte Sollwerte pruefbar,
ohne auf #419 zu warten.

| Pico Pin | GPIO | PPK2 | Bedeutung |
|----------|------|------|-----------|
| 4  | GP2 | D0 | Messfenster, umschliesst N Steps |
| 5  | GP3 | D1 | Forward |
| 6  | GP4 | D2 | Backward |
| 7  | GP5 | D3 | Optimizer |
| 3  | GND | GND | |
| 36 | 3V3 | VCC | Pegelreferenz, zwingend |

Eine Leitung je Phase, bewusst keine Binaerkodierung: bei einem 2-Bit-Code
wechseln am Uebergang 01->10 beide Bits, die Firmware kann sie nicht in
derselben Instruktion setzen, und bei 10 us Raster liest der PPK2 dann
irgendwann den Zwischenzustand als Phantomphase.

Messergebnis gegen die Firmware-Sollwerte:

| Phase | N/Fenster | t gemessen | t Soll | Abweichung | E/Step |
|-------|-----------|------------|--------|------------|--------|
| forward   | 10 | 2000,0 us | 2000 us | **0,00 %** | 122,458 uJ |
| backward  | 10 | 2500,0 us | 2500 us | **0,00 %** | 155,388 uJ |
| optimizer | 10 |  500,0 us |  500 us | **0,00 %** |  30,859 uJ |

Energiebilanz je Fenster: 3,0874 mJ gesamt gegen 3,0870 mJ Summe der Phasen,
also 0,01 % nicht zugeordnet.

**Zaehlung bis 2026-09-01 (measure.py) war 9 statt 10 fuer forward und
optimizer.** Die erste Forward-Phase beginnt exakt auf der Fensterflanke, die
letzte Optimizer-Phase endet darauf; `np.diff` ueber den Fensterausschnitt
sieht diese Flanken nicht, und beide Phasen fielen heraus. Die Analyse (heute
`rig.profiles.train_steps.analysis`)
nimmt seit dem Spooler-Umbau ein Sample Kontext auf jeder Seite mit und zaehlt
alle 10 -- so, wie die Firmware sie erzeugt (`STEPS_PER_WINDOW = 10`, jeder
Step alle drei Phasen). Die Tabelle oben zeigt die korrigierten N.

Alte CSVs (`logs/20260901-*_drift.csv`, Werte in `logs/*.log`) bleiben
vergleichbar: sie enthalten Mediane je Vorkommen, keine Summen. Nachgerechnet
am Trace `logs/20260901-162337_pico2_check.npz` (30 Fenster) mit beiden
Zaehlungen: backward und optimizer identisch, forward 121,044 gegen
121,032 uJ (0,01 %), `e_step_uJ` unveraendert, da es aus der Fensterenergie
kommt.

### DWT-Zyklenzaehler

Ueber SWD direkt aus dem laufenden RP2350 gelesen:

    DWT_CTRL = 0x40000001   NOCYCCNT (Bit 25) = 0 -> vorhanden
                            CYCCNTENA (Bit 0) = 1 -> laeuft
    CYCCNT   = 0x07a95e8d = 128.458.381 Zyklen

Auf dem RP2350 ist DWT-CYCCNT also nutzbar. Fuer den RP2040 steht der
Nachweis aus: ARMv6-M sieht architektonisch keinen Zyklenzaehler vor, das ist
hier aber Erwartung und nicht Messung. Die Selbsttest-Firmware meldet den
Befund als `dwt_cyccnt=yes|no` im Boot-Banner ueber UART -- auf dem Pico 1
nachpruefbar, sobald das Board wieder dranhaengt.

## Sample-Ausbeute: von 96,7 % auf 100 %

`collect()` brach urspruenglich nach Wanduhr ab und lieferte reproduzierbar
290000 statt 300000 Samples bei 3 s Fenster. Die fehlenden 10000 Samples sind
exakt 0,1 s -- und damit exakt `buffer_chunk_seconds` von `PPK2_MP`: dessen
Hintergrund-Thread gibt die Daten blockweise heraus, und der letzte, noch
nicht uebergebene Block ging bei jedem Aufruf verloren.

Seit `collect()` in Samples statt in Wanduhrzeit zaehlt (mit `grace_s` als
Sicherung gegen echte Geraeteverluste) liegt die Ausbeute bei 100,0 %. Fuer
die Integrale zwischen Marker-Flanken war der Verlust folgenlos, weil
angeschnittene Fenster ohnehin verworfen werden -- fuer absolute Energien
ueber ein ganzes Sammelfenster waere er ein systematischer Fehlbetrag von
3,3 % gewesen.

## Skripte (Stand nach der Inbetriebnahme)

| Datei | Zweck |
|-------|-------|
| `smoke_ppk2.py` | Gates 6a/6b/6e; Ausgang nur mit `--power-on` |
| `flash.py` | `.elf` per openocd flashen, Chip-Erkennung, `--power` |
| `uart_collect.py` | UART mitschneiden, toleranter Parser, Puffer-Drain |
| `rig-run` | Messjob: Flash -> Fenster -> Phasen -> results/ (siehe docs/DESIGN.md) |
| `drift.py` | Langzeitstabilitaet ueber Minuten, lineare Regression |
| `rig/` | Geraetesuche (VID/PID), PPK2-Wrapper, Logging |

## Langzeitstabilitaet (10 Minuten, 44 Stichproben)

Gemessen mit `drift.py`: DUT durchgehend versorgt, alle 15 s ein 2-Sekunden-
Fenster.

| Kennzahl | Drift ueber 10 min |
|----------|--------------------|
| Mittelstrom  | **-0,016 %** |
| Energie/Step | **-0,016 %** |

Keine messbare thermische Drift. Eine Kampagne mit vielen Messpunkten
hintereinander bekommt also keinen systematischen Fehler durch die
Reihenfolge der Messungen.

**Aber:** die erste Stichprobe nach dem Einschalten faellt heraus. Sie
enthaelt noch den Bootvorgang, liefert 18 statt 19-20 Marker-Fenster und einen
Mittelstrom von 14289 statt 16965 uA. Wer sie mitrechnet, bekommt eine
Regressionssteigung von +35 uA/min und haelt das fuer Erwaermung -- es ist
eine einzige Stichprobe. `drift.py` und `rig-run` verwerfen deshalb ein
Einschwing-Fenster, bevor sie zu zaehlen anfangen.

Bemerkenswert daran: `e_step_uJ` war gegen den Effekt weitgehend immun
(310,85 gegen 311,34 uJ, also 0,16 %), weil es nur ueber vollstaendige
Marker-Fenster integriert. Der Mittelstrom ueber das ganze Sammelfenster
zeigte 18 % Abweichung. Das ist das Argument fuer markergestuetzte Integrale
in einem Satz.

## Aufloesungsvermoegen

Wiederholstreuung ueber 10 Wiederholungen: **0,02 bis 0,03 %** bei E_step,
0,02 bis 0,03 % je Phase. Zwei Messpunkte, die sich um 1,21 % unterschieden,
wurden mit rund vierzigfachem Abstand zum Rauschen getrennt.

Praktisch heisst das: Unterschiede ab etwa **0,1 %** sind belastbar messbar.
