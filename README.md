# hil-energy-rig

Host-Seite eines Hardware-in-the-Loop-Rigs fuer Energie- und Latenzmessungen
an Mikrocontrollern (Raspberry Pi Pico / Pico 2). Eine Firmware auf dem DUT
treibt bis zu acht Signale (`signal 0` .. `signal 7`) und startet und beendet
die Messung ueber UART; das Rig misst den Strom (PPK2, 100 kS/s) und die
Signale und liefert je Signal Pulsdauer, Energie und Strom.

Die Schnittstelle zwischen Firmware und Rig steht in `INTERFACE.md`. Die zu
messende Firmware baut, wer misst; sie ist hier NICHT enthalten. `firmware/`
enthaelt die Bibliothek `rig_marker` (§ unten) und eine Selbsttest-Firmware,
die alle acht Signale und die UART-Schnittgenauigkeit validiert.

## Aufbau

Siehe `WIRING.md`. Kurzform:

    PC --USB-- Debug Probe --SWD+UART-- Pico <--3V3(Pin 36)-- PPK2 --USB-- PC

Die USB-Buchse des Pico bleibt leer. Seit dem 2026-09-15 haengen vier Rigs
am Rechner, benannt in Anschlussreihenfolge: rig-a Pico (RP2040), rig-b
Pico 2 (RP2350), rig-c Pico W, rig-d Pico 2 W -- je Board eigene Probe und
eigener PPK2, GP2..GP9 an D0..D7 (`signal 0` .. `signal 7`). Zuordnung in
`/srv/rig/registry/rigs.toml`. Die W-Boards teilen sich die `dut` mit ihrem
Basis-Board; wer ein bestimmtes Board braucht, pinnt `rig_id` im Manifest.

## Ablauf eines Jobs

1. Einreichen (`rigctl submit` oder `client/rig-remote`): ein Bundle aus
   `manifest.toml` und `.elf` (`INTERFACE.md` §5).
2. `rigd` reserviert das erste freie, gesunde Rig mit passender `dut` (oder
   das gepinnte `rig_id`) und startet `rig-run`.
3. `rig-run` schaltet die Versorgung ein, erkennt den Chip, flasht; die
   Firmware bootet, sendet `boot`/`spec` und dann `!rig,start` -- ab hier
   wird gemessen.
4. Die Messung endet mit `!rig,end` oder nach `max_duration_s`, je nachdem,
   was zuerst kommt. `timeout_s` begrenzt alles davor (Versorgung, Flashen,
   Booten, Warten auf `start`).
5. Ergebnisse werden geschrieben, das DUT ist stromlos, das Rig frei -- auf
   jedem Weg, auch bei Fehlern, Abbruch und Watchdog.

Mit `start = "boot"` im Manifest beginnt die Messung stattdessen beim
Einschalten nach dem Flashen; der Bootvorgang ist dann Teil der Spanne.

## Skripte

| Datei              | Zweck |
|--------------------|-------|
| `smoke_ppk2.py`    | PPK2-Smoke-Test; Ausgang bleibt aus, ausser mit `--power-on`. `--logic` wertet `signal 0` .. `signal 7` aus. |
| `flash.py`         | `.elf` per openocd/CMSIS-DAP ueber die Probe flashen, Chip-Erkennung, `--power` |
| `uart_collect.py`  | UART-Zeilen von der Probe-Bruecke einsammeln; zeigt Banner und Steuerereignisse `!rig,start`/`!rig,end` |
| `drift.py`         | Langzeitstabilitaet: Mittelstrom, Fensterenergie, Energie je Puls fuer `--signals`, lineare Regression |
| `rigd` / `rigctl` / `rig-run` | Spooler, CLI und Executor -- siehe `docs/DESIGN.md`, Installation in `deploy/INSTALL.md` |
| `rig-analyze`      | `channels.csv` eines fertigen Jobs aus dem gespeicherten Trace neu rechnen (solange der Trace da ist) |
| `client/rig-remote` | Client fuer Einreichende: Jobs vom eigenen Rechner einreichen, abwarten, pruefen und abholen -- siehe `client/README.md` |
| `rig/`             | gemeinsame Module: Geraetesuche per VID/PID, PPK2 mit eigenem Fetch-Thread, UART-Protokoll, Analyse, Logging |

Logs und CSVs der Handwerkzeuge landen mit Zeitstempel in `logs/`.

## Ergebnisse

Ergebnisse eines Jobs liegen unter `/srv/rig/spool/done/<job-id>/results/`
(gescheiterte unter `failed/`, mit allem, was bis dahin geschrieben war):

| Datei | Inhalt |
|---|---|
| `channels.csv` | Schema 2: je `signal 0` .. `signal 7` Flanken, vollstaendige High-Pulse, Median-Dauer und -Energie je Puls, Summen, Strom, Tastgrad, erste/letzte Flanke; Zeile `total` mit Energie, Dauer und mittlerem Strom der Spanne |
| `uart.csv` | jede UART-Zeile mit Empfangszeit: `phase,t,line,event` (`preflash`, `pre`, `measure`, `post`) |
| `meta.toml` | Herkunft (Chip, Seriennummern, Verdrahtung, Versionen), `start_mode`, `end_reason`, `job_status`, Messbeginn/-ende, Dauer, Energie, `stream_gap_ms`, Steuerereignisse |
| `trace_current_uA.npy`, `trace_bits.npy` | rohe Samples der Spanne: float32 uA und uint8 (Bit n = `signal n`), 100 kS/s; nach `trace_retention_days` geloescht |
| `run.log` | Log des Laufs |

Ein Trace braucht rund 1,8 GB je Stunde Spanne (bis 7,2 GB bei 4 h). Auch
nach einem abgebrochenen Job ist er lesbar (Laenge aus der Dateigroesse);
`meta.toml` sagt dann `end_reason = "incomplete"`. Plots aus diesen Dateien
gehoeren zum jeweiligen Benchmark, nicht hierher; das Rig haelt nur die
Formate stabil (`channels.csv` traegt die Schemanummer). Ergebnisse aelterer
Versionen (`energy.csv`, `trace_<n>.npz`) bleiben lesbar, werden aber nicht
neu ausgewertet.

`rigctl check <job-id>` prueft einen fertigen Job: Dateien vollstaendig,
`end_reason` `end` oder `max_duration`, `job_status = ok`, kein geklemmter
Schnitt, kein Ende durch die Wanduhr-Notbremse (`ended_by_wall_clock`),
`|stream_gap_ms|` in der Toleranz, Schema 2. Getriebene Signale ohne Flanken,
ignorierte Ereignisse und Neustarts des DUT sind Hinweise, keine Fehler,
ebenso ein nach `trace_retention_days` geloeschter Trace (beide Dateien weg);
fehlt nur eine der beiden Trace-Dateien, scheitert der Check.

## Konventionen

* Python ausschliesslich ueber `uv` (`uv run python <skript>.py`).
* Serielle Geraete werden ueber USB-VID/PID gesucht, nie ueber `ttyACM0`:
  Probe (`2e8a:000c`) und PPK2 (`1915:c00a`) enumerieren beide als CDC-ACM.
* Der PPK2-Ausgang startet immer aus; `Ppk2Rig` schaltet ihn auf jedem
  Exit-Pfad wieder ab.
* Release: Version in `pyproject.toml` und `rig/__init__.py` bumpen (ein
  Test haelt beide gleich), `uv lock`, auf `master` pushen. Der Workflow
  `.github/workflows/release.yml` laesst die Tests laufen und legt dann Tag
  `v<version>` und ein GitHub-Release an, falls der Tag noch fehlt. Firmware,
  die `rig_marker` per FetchContent einbindet, pinnt diesen Tag.
* Deployment: `sudo rig-install` holt den neuesten Tag von GitHub nach
  `/opt/hil-energy-rig` (`sudo rig-install master` fuer einen Vorabstand).
  `rigctl version` zeigt installierte Version, Firmware-Stempel und den
  neuesten Tag; ein taeglicher Timer meldet neue Tags per Telegram, deployt
  aber nie von selbst (`deploy/INSTALL.md`, Abschnitte Versions und
  Upgrading).

## Tests

    uv run pytest -q                  # ohne Hardware, inkl. Fake-Backend-End-to-End durch rigd
    rigctl selftest rig-a --runs 5    # mit Hardware: fuenf Selbsttest-Jobs, alle acht Signale, Schnittgenauigkeit

## Firmware bauen

    cd firmware
    cmake -S . -B build -G Ninja -DPICO_SDK_PATH=/home/leo/work/pico-sdk
    cmake --build build
    # -> build/rig_selftest.elf (PICO_BOARD=pico; -DPICO_BOARD=pico2 fuer den RP2350)
    # Handbauten laufen ueber rigctl selftest <rig> --elf <pfad>

Fuer das Deployment baut `deploy/install.sh` die Selbsttest-Firmware selbst
aus den von GitHub geholten Quellen (ein Elf je DUT); der Handbau hier ist
nur fuer die Entwicklung. Die Selbsttest-Firmware sendet `!rig,start`, hebt
50 ms spaeter in 20 Rahmen zu 100 ms alle acht Signale mit einem gemeinsamen
Registerschreibzugriff und laesst `signal n` nach (n+1) ms fallen -- jeder
Draht hat seine eigene Signatur, eine Vertauschung faellt auf --, und sendet
50 ms nach der letzten Flanke `!rig,end`. `rigctl selftest` prueft Pulszahl,
Pulsbreiten, gemeinsame Flanke, die Schnittgenauigkeit (+-20 ms) und die
Streuung ueber die Jobs.

## rig_marker: Signale und UART aus der Firmware

`firmware/rig_marker/` ist die Bibliothek, mit der eine Firmware an das Rig
andockt (`INTERFACE.md` §4). Sie treibt `signal 0` .. `signal 7` (GPIO
`pin_d0` .. `pin_d0+7`, Default GP2; nur die Bits in `cfg.signals`), sendet
`boot`/`spec` und die Steuerzeilen. Die Selbsttest-Firmware benutzt sie
selbst, `rigctl selftest` validiert damit die Bibliothek bei jedem Lauf.
Host-Backend (`cc`, stdout) fuer Tests ohne Hardware:
`tests/test_rig_marker_host.py`.

    rig_config_t cfg = { .name = "my_benchmark", .config_id = "my_benchmark",
                         .sys_clk_khz = 150000, .pin_d0 = 2, .signals = 0x01 };
    rig_init(&cfg);
    rig_measure_start();
    rig_signal_set(0, 1); work(); rig_signal_set(0, 0);
    rig_measure_end();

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

Alle Gates aus der Inbetriebnahme sind durchlaufen. Kernzahlen (damalige
Selbsttest-Firmware, 10-Hz-Puls auf D0):

| Groesse | Wert |
|---------|------|
| Samplerate | 100 kSa/s (10 us), Ausbeute damals 96,7 % im Sammelfenster (behoben, s. u.) |
| Puls auf D0 | 50,3 % High-Anteil, 10 Hz, 30 vollstaendige Pulse in 3 s |
| Pulsdauer | median 50,34 ms, Streuung 0,000 ms |
| **Signal-zu-Strom-Versatz** | **+30 us** (3 Samples) -- Halbwert des Stromanstiegs relativ zur Flanke |
| Strom high / low | 26302 uA / 23925 uA |
| Energie je Puls | median 4,52 mJ |

Zwei Befunde, die das Messdesign betreffen:

**1. Stromschwellen taugen nicht zur Zuordnung.** Der Kontrast zwischen
Rechnen und Warten betraegt auf dem RP2040 nur rund 10 %, weil bei `sleep_ms()`
zwar der Kern haelt, aber alle Takte weiterlaufen. Ein ungeglaetteter
Schwellwert auf dem Rohstrom findet 6953 Hz -- reines Rauschen. Die
Zuordnung MUSS ueber die Signal-GPIOs laufen.

**2. Fremdverbraucher erscheinen als bimodale Energie, nicht als Streuung.**
Die Onboard-LED des Selbsttests zieht 2,63 mA und verschiebt die Energie je
Puls um 10,5 % (4,52 mJ gegen 4,09 mJ), in Bloecken von 10 Pulsen
entsprechend ihrem 1-Hz-Takt. Wer nur Mittelwert und Standardabweichung
anschaut, haelt das faelschlich fuer Rauschen. Peripherie waehrend der Messung
konstant halten (`INTERFACE.md` §2).

## Pulsdauern gegen Sollwerte (2026-09-01, DUT: Pico 2 / RP2350)

Die damalige Selbsttest-Firmware gab Pulse vor, deren Dauer sie selbst
festlegte -- die Host-Auswertung war damit gegen bekannte Sollwerte pruefbar.

| Signal | Pulse/Rahmen | t gemessen | t Soll | Abweichung |
|--------|--------------|------------|--------|------------|
| D1 | 10 | 2000,0 us | 2000 us | **0,00 %** |
| D2 | 10 | 2500,0 us | 2500 us | **0,00 %** |
| D3 | 10 |  500,0 us |  500 us | **0,00 %** |

Energiebilanz je Rahmen: 3,0874 mJ gesamt gegen 3,0870 mJ Summe der Pulse,
also 0,01 % nicht zugeordnet. Bis 2026-09-01 fehlten Pulse, die exakt auf
einer Flanke des umschliessenden Rahmens begannen oder endeten (`np.diff`
ueber einen Ausschnitt sieht diese Flanke nicht); die Analyse zaehlt seitdem
jeden vollstaendigen Puls.

## Sample-Ausbeute: von 96,7 % auf 100 %

`collect()` brach urspruenglich nach Wanduhr ab und lieferte reproduzierbar
290000 statt 300000 Samples bei 3 s Fenster. Die fehlenden 10000 Samples sind
exakt 0,1 s -- und damit exakt `buffer_chunk_seconds` von `PPK2_MP`: dessen
Hintergrund-Thread gibt die Daten blockweise heraus, und der letzte, noch
nicht uebergebene Block ging bei jedem Aufruf verloren.

Seit v0.5.0 liest `Ppk2Rig` den PPK2 mit eigenem Fetch-Thread: jeder Rohblock
wird mit der monotonen Uhr gestempelt und gezaehlt, nichts wird stillschweigend
verworfen, leere Lesevorgaenge werden nie dekodiert. `collect()` der
Handwerkzeuge zaehlt in Samples, nicht nach Wanduhr. Fuer Integrale zwischen
Flanken war der alte Verlust folgenlos -- fuer absolute Energien ueber eine
ganze Spanne waere er ein systematischer Fehlbetrag von 3,3 % gewesen.

## Langzeitstabilitaet (10 Minuten, 44 Stichproben)

Gemessen mit `drift.py`: DUT durchgehend versorgt, alle 15 s ein 2-Sekunden-
Fenster.

| Kennzahl | Drift ueber 10 min |
|----------|--------------------|
| Mittelstrom      | **-0,016 %** |
| Energie je Puls  | **-0,016 %** |

Keine messbare thermische Drift. Eine Kampagne mit vielen Messpunkten
hintereinander bekommt also keinen systematischen Fehler durch die
Reihenfolge der Messungen.

**Aber:** die erste Stichprobe nach dem Einschalten faellt heraus. Sie
enthaelt noch den Bootvorgang, liefert 18 statt 19-20 Pulse und einen
Mittelstrom von 14289 statt 16965 uA. Wer sie mitrechnet, bekommt eine
Regressionssteigung von +35 uA/min und haelt das fuer Erwaermung -- es ist
eine einzige Stichprobe. `drift.py` verwirft deshalb das erste Fenster nach
dem Einschalten. `rig-run` misst ohnehin erst ab `!rig,start`; mit
`start = "boot"` ist der Bootvorgang gewollt Teil der Spanne.

Die Energie je Puls war gegen den Effekt weitgehend immun (310,85 gegen
311,34 uJ, also 0,16 %), weil sie nur ueber vollstaendige Pulse integriert;
der Mittelstrom ueber das ganze Fenster zeigte 18 % Abweichung. Das ist das
Argument fuer Integrale zwischen Signalflanken in einem Satz.

## Aufloesungsvermoegen

Wiederholstreuung ueber 10 Wiederholungen: **0,02 bis 0,03 %** bei der
Energie je Puls. Zwei Messpunkte, die sich um 1,21 % unterschieden, wurden mit
rund vierzigfachem Abstand zum Rauschen getrennt.

Praktisch heisst das: Unterschiede ab etwa **0,1 %** sind belastbar messbar.
