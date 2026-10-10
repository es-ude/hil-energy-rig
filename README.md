# hil-energy-rig

Hardware-in-the-Loop-Rig fuer Energie- und Latenzmessungen an Mikrocontrollern
(Raspberry Pi Pico / Pico 2, je auch als W-Variante). Die Firmware auf dem DUT
treibt bis zu acht Signale (`signal 0` .. `signal 7`) und startet und beendet
die Messung ueber UART; das Rig misst den Strom (PPK2, 100 kS/s) und die
Signale und liefert je Signal Pulsdauer, Energie und Strom.

Dieses Repository enthaelt die Host-Seite (Spooler `rigd`, CLI `rigctl`,
Executor `rig-run`, Client `rig-remote`), die Firmware-Bibliothek `rig_marker`
und eine Selbsttest-Firmware. Die zu messende Firmware baut, wer misst; sie
ist hier NICHT enthalten.

## Inhalt

**Teil A -- Fuer Nutzer (wer misst)**

1. [Was das Rig misst](#was-das-rig-misst)
2. [Die Rigs](#die-rigs)
3. [Firmware anbinden: rig_marker](#firmware-anbinden-rig_marker)
4. [Einen Job einreichen](#einen-job-einreichen)
5. [Ablauf eines Jobs](#ablauf-eines-jobs)
6. [Ergebnisse und Pruefung](#ergebnisse-und-pruefung)
7. [Regeln fuer belastbare Messungen](#regeln-fuer-belastbare-messungen)

**Teil B -- Messergebnisse des Rigs (was Nutzer wissen sollten)**

8. [Genauigkeit und Streuung (v0.5.0, 2026-10-10)](#genauigkeit-und-streuung-v050-2026-10-10)
9. [Unterschiede zwischen den Boards](#unterschiede-zwischen-den-boards)
10. [Befunde aus der Inbetriebnahme (2026-09)](#befunde-aus-der-inbetriebnahme-2026-09)

**Teil C -- Fuer Serveradmins**

11. [Installation, Upgrade, Versionen](#installation-upgrade-versionen)
12. [Registry und Selbsttest](#registry-und-selbsttest)
13. [Betrieb: Speicher, Benachrichtigungen, Uhrzeit](#betrieb-speicher-benachrichtigungen-uhrzeit)
14. [Toolchain auf diesem Host](#toolchain-auf-diesem-host)
15. [Entwicklung: Skripte, Tests, Firmware, Release](#entwicklung-skripte-tests-firmware-release)

Weitere Dokumente:

| Dokument | Fuer wen | Inhalt |
|---|---|---|
| `INTERFACE.md` | Nutzer | Schnittstelle Firmware <-> Rig: Signale, UART-Protokoll, Manifest, Zeitbasis und Genauigkeit |
| `client/README.md` | Nutzer | `rig-remote`: Jobs vom eigenen Rechner einreichen und abholen |
| `WIRING.md` | Admins | Verkabelung eines Rigs, Reihenfolge der Inbetriebnahme |
| `deploy/INSTALL.md` | Admins | Installation, Upgrade, Benachrichtigungen, Selbsttest |
| `docs/DESIGN.md` | Entwickler | Aufbau von Spooler, Executor und Spool |
| `examples/README.md` | Admins, Entwickler | Test-Firmwares fuer Abbruch, lange Spannen und Start-Timeout |

---

# Teil A -- Fuer Nutzer

## Was das Rig misst

    PC --USB-- Debug Probe --SWD+UART-- Pico <--3V3(Pin 36)-- PPK2 --USB-- PC

* **Strom** auf der 3V3-Schiene des Pico, 100 kS/s (alle 10 us ein Sample),
  versorgt vom PPK2. Die USB-Buchse des Pico bleibt leer.
* **Acht Signale** `signal 0` .. `signal 7` (GP2..GP9 an D0..D7 des PPK2),
  sample-genau zum Strom.
* **UART** der Firmware ueber die Debug Probe: Banner, Steuerzeilen
  `!rig,start` / `!rig,end`, eigene Ausgaben.

Daraus berechnet das Rig je Signal die Pulsdauer, die Energie je Puls, Summen,
Strom und Tastgrad, und fuer die ganze Spanne Energie, Dauer und mittleren
Strom. Die Zuordnung der Energie zur Arbeit laeuft immer ueber die Signale --
siehe [Regeln](#regeln-fuer-belastbare-messungen).

## Die Rigs

| `rig_id` | Board | `dut` | Besonderheit |
|---|---|---|---|
| `rig-a` | Pico | `rp2040` | |
| `rig-b` | Pico 2 | `rp2350` | |
| `rig-c` | Pico W | `rp2040` | CYW43-Funkchip auf derselben 3V3-Schiene, zieht messbar mehr |
| `rig-d` | Pico 2 W | `rp2350` | CYW43-Funkchip auf derselben 3V3-Schiene, zieht messbar mehr |

`dut` kennt nur `rp2040` und `rp2350`; die W-Boards teilen sich die `dut` mit
ihrem Basis-Board. **Ein Job ohne `rig_id` landet auf dem ersten freien Rig
mit passender `dut` -- also mal auf dem W-, mal auf dem Basis-Board.** Die
Boards unterscheiden sich um 1 bis 3 % in der Energie
([Messwerte](#unterschiede-zwischen-den-boards)), und `meta.toml` nennt nur
`rig_id`, `dut` und Seriennummern, nicht das Board. Fuer vergleichbare
Messreihen deshalb immer `rig_id` im Manifest pinnen.

Die massgebliche Zuordnung steht in `/srv/rig/registry/rigs.toml`.

## Firmware anbinden: rig_marker

`firmware/rig_marker/` ist die Bibliothek, mit der eine Firmware an das Rig
andockt (`INTERFACE.md` §4). Sie treibt `signal 0` .. `signal 7` (GPIO
`pin_d0` .. `pin_d0+7`, Default GP2; nur die Bits in `cfg.signals`), sendet
`boot`/`spec` und die Steuerzeilen.

    rig_config_t cfg = { .name = "my_benchmark", .config_id = "my_benchmark",
                         .sys_clk_khz = 150000, .pin_d0 = 2, .signals = 0x01 };
    rig_init(&cfg);
    rig_measure_start();                          // sendet !rig,start
    rig_signal_set(0, 1); work(); rig_signal_set(0, 0);
    rig_measure_end();                            // sendet !rig,end

Einbinden per CMake-FetchContent mit gepinntem Release-Tag (`v<version>`).
Die Selbsttest-Firmware benutzt dieselbe Bibliothek, `rigctl selftest`
validiert sie also bei jedem Lauf. Ein Host-Backend (`cc`, stdout) fuer Tests
ohne Hardware: `tests/test_rig_marker_host.py`.

## Einen Job einreichen

Ein Bundle ist ein Verzeichnis mit `manifest.toml` und dem `.elf`
(vollstaendig in `INTERFACE.md` §5):

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "…"
config_id = "my_benchmark"          # muss der spec-Zeile entsprechen

[rig]
dut    = "rp2350"
rig_id = "rig-b"                    # empfohlen, siehe "Die Rigs"

[measurement]
max_duration_s = 120     # Pflicht, Zahl in [0.00001, 14400]; Obergrenze ab Messbeginn
timeout_s      = 60      # Pflicht, ganze Zahl in (0, 3600]; Start bis Messbeginn
# start        = "uart"  # optional: "uart" (Default) | "boot"
```

Schluessel frueherer Versionen (`repeats`, `seconds_per_repeat`, `profile`,
`n_steps`) und unbekannte Schluessel in `[measurement]` werden abgewiesen.

**Vom eigenen Rechner** (empfohlen): `rig-remote run <bundle>` laedt hoch,
reiht ein, wartet, prueft und holt die Ergebnisse ab -- Einrichtung in
`client/README.md`.

**Auf der Workstation:** Bundle unter `/srv/rig/spool/staging/$USER/<name>/`
ablegen, dann

    rigctl submit <bundle>        # gibt die Job-ID aus
    rigctl list                   # alle Jobs mit Zustand und Rig
    rigctl status <job-id>
    rigctl cancel <job-id>        # eigenen Job abbrechen, wartend oder laufend
    rigctl check <job-id>         # Plausibilitaetspruefung eines fertigen Jobs

## Ablauf eines Jobs

1. `rigd` reserviert das gepinnte `rig_id` oder das erste freie, gesunde Rig
   mit passender `dut` und startet `rig-run`.
2. `rig-run` schaltet die Versorgung ein, erkennt den Chip und flasht; die
   Firmware bootet, sendet `boot`/`spec` und dann `!rig,start` -- ab hier
   wird gemessen.
3. Die Messung endet mit `!rig,end` oder nach `max_duration_s`
   (sample-genau), je nachdem, was zuerst kommt. `timeout_s` begrenzt alles
   davor (Versorgung, Flashen, Booten, Warten auf `start`); kommt bis dahin
   kein `start`, scheitert der Job.
4. Ergebnisse werden geschrieben, das DUT ist stromlos, das Rig frei -- auf
   jedem Weg, auch bei Fehlern, Abbruch und Watchdog.

Mit `start = "boot"` beginnt die Messung stattdessen beim Einschalten nach dem
Flashen; der Bootvorgang ist Teil der Spanne, `!rig,start` wird ignoriert und
`!rig,end` beendet die Messung (`INTERFACE.md` §5).

## Ergebnisse und Pruefung

Ergebnisse liegen unter `/srv/rig/spool/done/<job-id>/results/` (gescheiterte
Jobs unter `failed/`, mit allem, was bis dahin geschrieben war):

| Datei | Inhalt |
|---|---|
| `channels.csv` | Schema 2: je `signal 0` .. `signal 7` Flanken, vollstaendige High-Pulse, Median-Dauer und -Energie je Puls, Summen, Strom, Tastgrad, erste/letzte Flanke; Zeile `total` mit Energie, Dauer und mittlerem Strom der Spanne |
| `uart.csv` | jede UART-Zeile mit Empfangszeit: `phase,t,line,event` (`preflash`, `pre`, `measure`, `post`) |
| `meta.toml` | Herkunft (Rig, Chip, Seriennummern, Verdrahtung, Versionen), `start_mode`, `end_reason`, `job_status`, Messbeginn/-ende, Dauer, Energie, `stream_gap_ms`, Steuerereignisse |
| `trace_current_uA.npy`, `trace_bits.npy` | rohe Samples der Spanne: float32 uA und uint8 (Bit n = `signal n`), 100 kS/s; nach `trace_retention_days` (derzeit 30 Tage) geloescht |
| `run.log` | Log des Laufs |

Wer die Traces braucht, holt sie innerhalb der Aufbewahrungsfrist ab.
`rig-analyze` rechnet `channels.csv` aus einem noch vorhandenen Trace neu.
Ergebnisse aelterer Versionen (`energy.csv`, `trace_<n>.npz`) bleiben lesbar,
werden aber nicht neu ausgewertet.

`rigctl check <job-id>` prueft einen fertigen Job: Dateien vollstaendig,
`end_reason` `end` oder `max_duration`, `job_status = ok`, kein geklemmter
Schnitt, kein Ende durch die Wanduhr-Notbremse (`ended_by_wall_clock`),
`|stream_gap_ms|` hoechstens `max(20 ms, 100 ppm * Dauer)`, Schema 2.
Getriebene Signale ohne Flanken, ignorierte Ereignisse und Neustarts des DUT
sind Hinweise, keine Fehler, ebenso ein nach Ablauf der Frist geloeschter
Trace (beide Dateien weg); fehlt nur eine der beiden Trace-Dateien, scheitert
der Check.

## Regeln fuer belastbare Messungen

* **Energie ueber Signale zuordnen, nie ueber Stromschwellen.** Der Kontrast
  zwischen Rechnen und Warten betraegt auf dem RP2040 nur rund 10 %
  ([Befund](#befunde-aus-der-inbetriebnahme-2026-09)). Die gemessene Arbeit
  in ein eigenes Signal einrahmen; Flanken und Integrale zwischen Flanken
  sind sample-genau.
* **Ruhe auf der Schiene** (`INTERFACE.md` §2): LED aus, waehrend der Spanne
  nicht ueber UART senden, Peripherie konstant halten statt takten.
  Fremdverbraucher erscheinen als bimodale Energie, nicht als Streuung.
* **`rig_id` pinnen**, wenn Messungen verglichen werden
  ([Die Rigs](#die-rigs)).
* **Vergleiche moeglichst innerhalb eines Jobs anstellen.** Wiederholungen
  innerhalb eines Jobs streuen um 0,02 bis 0,03 %, getrennte Jobs (jeweils
  neu geflasht und neu versorgt) um 0,07 bis 0,32 %
  ([Messwerte](#genauigkeit-und-streuung-v050-2026-10-10)). Wer ueber Jobs
  hinweg vergleicht, misst mehrere Jobs je Variante.
* **Die Summen der Spanne** (Zeile `total`) haengen am UART-Schnitt, der
  einige Millisekunden genau ist. Wer eine sample-genaue Spanne braucht,
  wertet ein eigenes Signal aus (`INTERFACE.md` §6).
* **Wanduhrzeiten** in `meta.toml` und Job-IDs kommen von der Uhr der
  Workstation; Dauern und Schnittfehler haengen davon nicht ab
  ([Uhrzeit](#betrieb-speicher-benachrichtigungen-uhrzeit)).

---

# Teil B -- Messergebnisse des Rigs

## Genauigkeit und Streuung (v0.5.0, 2026-10-10)

Gemessen mit `rigctl selftest <rig> --runs 5`, zwei Runden auf allen vier
Rigs, zusammen 40 Jobs, alle bestanden. Die Selbsttest-Firmware hebt 50 ms
nach `!rig,start` in 20 Rahmen zu 100 ms alle acht Signale und sendet 50 ms
nach der letzten Flanke `!rig,end`; daraus folgen die Schnittfehler
(`INTERFACE.md` §6, positiv = Schnitt zu spaet).

| Groesse | RP2040 (rig-a, rig-c) | RP2350 (rig-b, rig-d) | Grenze |
|---|---|---|---|
| Startschnitt `sync_start_error_ms` | -3,2 .. -2,0 ms | -3,1 .. -1,9 ms | +-20 ms |
| Endschnitt `sync_end_error_ms` | -3,1 .. -0,2 ms | -3,1 .. -0,1 ms | +-20 ms |
| `stream_gap_ms` (Betrag, max.) | 0,17 ms | 0,06 ms | `max(20 ms, 100 ppm * Dauer)` |
| geklemmte Schnitte | keine | keine | -- |
| Streuung `signal 7` e_high ueber 5 Jobs | 0,25 .. 0,32 % | 0,07 .. 0,23 % | 0,5 % |

Was das fuer Nutzer heisst:

* **Der UART-Schnitt liegt 0,1 bis 3,2 ms zu frueh**, auf beiden Chips gleich.
  Das betrifft nur die Summen der Spanne (Zeile `total`), nicht Flanken und
  Integrale zwischen Flanken.
* **Keine verlorenen Samples** in 2-s-Spannen: der Versatz des Sample-Stroms
  aendert sich um weniger als zwei Zehntel Millisekunden.
* **Streuung zwischen Jobs 0,07 bis 0,32 %** (Standardabweichung durch
  Median) der Energie je Puls -- rund zehnmal mehr als zwischen Wiederholungen
  innerhalb eines Jobs (0,02 bis 0,03 %, siehe unten). Unterschiede ab etwa
  0,1 % sind innerhalb eines Jobs belastbar, ueber getrennte Jobs hinweg
  erst ab etwa 0,5 % oder mit mehreren Jobs je Variante.
* **Das Ende nach `max_duration_s` ist sample-genau:** 1 s, 3 s und 3900 s
  ergaben genau 100 000, 300 000 und 390 000 000 Samples.
* **Lange Spannen** (3900 s, 2026-10-10, `examples/rig_no_end`): alle 39 000
  Pulse gezaehlt, `stream_gap_ms` -25 und -37 ms (Grenze 390 ms). Die letzte
  Flanke lag innerhalb von 1 ppm dort, wo der Takt des DUT sie erwarten
  laesst -- die Abweichung ist Uhrendrift zwischen PPK2 und Host (6 bis
  9 ppm), kein Sample-Verlust. Die Auswertung dauert danach wenige Sekunden.
* **Abbruch** (`rigctl cancel`): die Spanne endet rund 1 s nach dem Request,
  Trace, `meta.toml` und `uart.csv` bleiben erhalten, ausgewertet wird nicht.

## Unterschiede zwischen den Boards

Energie eines Selbsttest-Rahmens (`signal 7`, `e_high_uJ`, Median ueber 10
Jobs je Rig, v0.5.0-Selbsttest-Firmware, 2026-10-10):

| Rig | Board | Energie je Rahmen | gegen Basis-Board |
|---|---|---|---|
| rig-a | Pico (RP2040) | 636,8 uJ | -- |
| rig-c | Pico W (RP2040) | 644,4 uJ | **+1,2 %** |
| rig-b | Pico 2 (RP2350) | 475,3 uJ | -- |
| rig-d | Pico 2 W (RP2350) | 488,0 uJ | **+2,7 %** |

Die W-Boards ziehen mehr, weil der CYW43-Funkchip an derselben 3V3-Schiene
haengt -- auch im Power-down (WL_REG_ON bleibt low, `WIRING.md` §6). Die
beiden Boards einer `dut` sind deshalb **nicht austauschbar**, wenn absolute
Energien verglichen werden. Der RP2350 braucht fuer denselben Rahmen rund
25 % weniger als der RP2040; das ist eine Eigenschaft der Chips, kein
Messfehler.

## Befunde aus der Inbetriebnahme (2026-09)

Gemessen mit der damaligen Selbsttest-Firmware; die Aussagen gelten weiter,
die absoluten Energien nicht (andere Firmware).

**Zeitbezug und Pulsdauern.** Signal-zu-Strom-Versatz +30 us (3 Samples,
Halbwert des Stromanstiegs relativ zur Flanke, Pico). Vorgegebene Pulsdauern
von 500, 2000 und 2500 us wurden auf dem Pico 2 mit 0,00 % Abweichung
gemessen; die Energiebilanz je Rahmen (gesamt gegen Summe der Pulse) wich um
0,01 % ab.

**Stromschwellen taugen nicht zur Zuordnung.** Auf dem RP2040 laufen bei
`sleep_ms()` alle Takte weiter; der Kontrast zwischen Rechnen und Warten
betraegt nur rund 10 %. Ein Schwellwert auf dem Rohstrom fand 6953 Hz --
reines Rauschen.

**Fremdverbraucher sind bimodal.** Die Onboard-LED (2,63 mA) verschob die
Energie je Puls um 10,5 % (4,52 gegen 4,09 mJ), in Bloecken nach ihrem
1-Hz-Takt. Mittelwert und Standardabweichung lassen das wie Rauschen
aussehen.

**Keine thermische Drift.** Ueber 10 Minuten (44 Stichproben, `drift.py`)
drifteten Mittelstrom und Energie je Puls um -0,016 %. Die Reihenfolge der
Messungen einer Kampagne erzeugt also keinen systematischen Fehler. Die erste
Stichprobe nach dem Einschalten enthielt noch den Bootvorgang (Mittelstrom
14289 statt 16965 uA) und haette eine Scheindrift von +35 uA/min erzeugt;
`rig-run` misst ohnehin erst ab `!rig,start`. Die Energie je Puls war gegen
den Effekt fast immun (0,16 % gegen 18 % beim Mittelstrom) -- das Argument
fuer Integrale zwischen Signalflanken.

**Aufloesung innerhalb eines Jobs.** Wiederholstreuung ueber 10
Wiederholungen 0,02 bis 0,03 % der Energie je Puls; zwei Messpunkte mit
1,21 % Unterschied lagen rund vierzigfach ueber dem Rauschen.

**Sample-Ausbeute.** Bis v0.5.0 ging am Ende jeder Erfassung der letzte
0,1-s-Block des PPK2 verloren (96,7 % Ausbeute bei 3 s). Seit v0.5.0 liest
`Ppk2Rig` mit eigenem Fetch-Thread, stempelt und zaehlt jeden Rohblock und
verwirft nichts; fuer absolute Energien ganzer Spannen waere der alte Verlust
ein Fehlbetrag von 3,3 % gewesen, Integrale zwischen Flanken waren nicht
betroffen.

---

# Teil C -- Fuer Serveradmins

## Installation, Upgrade, Versionen

Alles Weitere steht in `deploy/INSTALL.md`. Kurzform:

    sudo rig-install              # neuesten Tag von GitHub nach /opt/hil-energy-rig
    sudo rig-install v0.5.0       # bestimmten Tag; "master" fuer einen Vorabstand
    rigctl version                # installierte Version, Firmware-Stempel, neuester Tag

* `rig-install` baut die Selbsttest-Firmware je DUT mit pico-sdk und
  Toolchain des Admins (`PICO_SDK_PATH`, Default `~/work/pico-sdk`) nach
  `/opt/hil-energy-rig/firmware/build/rig_selftest-<dut>.elf` (+ `.stamp`).
* **Jede Installation startet `rigd` neu, auch eine Wiederholung mit
  demselben Tag; ein laufender Job wird dabei abgebrochen.** Vorher
  `rigctl list` pruefen.
* Ein taeglicher Timer (`rig-version-check.timer`) meldet neue Tags per
  `notify_hook`, installiert aber nie selbst.
* **Upgrade von 0.4.x** (`deploy/INSTALL.md`, "Upgrading from 0.4.x"): der
  Installer zieht von den alten Pfaden (Tabelle dort) nach
  `/opt/hil-energy-rig` und `/etc/hil-energy-rig/` um, kopiert `rigd.toml`
  und `telegram.token`, ersetzt die udev-Regel und das profile.d-Skript und
  kommentiert `selftest_e_step_uJ` in der Registry aus (Original als
  `rigs.toml.bak-<datum>`). Die alten Verzeichnisse bleiben stehen. Danach
  neu kalibrieren (naechster Abschnitt) -- dabei auch `selftest_spread_pct`
  pruefen: Werte aus 0.4.x passen nicht zur neuen Firmware.

Konfiguration: `/etc/hil-energy-rig/rigd.toml` (Spool, Registry, Log,
`trace_retention_days`, `notify_hook`, `rig_run`; Vorlage
`deploy/rigd.toml.example`). `rigd` liest Config und Registry **nur beim
Start**: nach Aenderungen `sudo systemctl restart rigd`.

## Registry und Selbsttest

`/srv/rig/registry/rigs.toml` (Vorlage `deploy/rigs.toml.example`) beschreibt
je Rig `dut`, `probe_serial`, `ppk2_serial`, `wiring`, `logic_map`, `notes`
und die Selbsttest-Grenzen. Weicht eine Seriennummer ab, bricht `rig-run` den
Job ab. Unbekannte Schluessel werden ohne Meldung ignoriert -- ein Feld fuer
die Board-Variante (W oder nicht) gibt es nicht, sie steht nur in `notes`.

**Abnahme nach jeder Neuverdrahtung** (vorher `wiring` erhoehen):

    rigctl selftest <rig> --runs 5

Fuenf Selbsttest-Jobs, an das Rig gepinnt. Geprueft werden je Job alle acht
Signale mit eigener Pulsbreite (`signal n` faellt nach (n+1) ms, eine
Vertauschung faellt auf), die gemeinsame steigende Flanke, die Genauigkeit des
UART-Schnitts (+-20 ms) und ueber die Jobs die Energie von `signal 7`:

| Schluessel | Bedeutung | Stand 2026-10-10 |
|---|---|---|
| `selftest_e_frame_uJ = [lo, hi]` | Band fuer den Median von `signal 7` e_high (optional) | +-1,5 % um den Median der Kalibrierung, je Rig |
| `selftest_spread_pct` | Grenze fuer die Streuung ueber die Jobs (Default 0,5 %) | 0,5 % auf allen Rigs |

Die Bands gelten nur fuer die Selbsttest-Firmware des jeweiligen Stands
(`.stamp`); nach einer neuen Selbsttest-Firmware neu kalibrieren. Mehrere
`rigctl selftest` gleichzeitig zu starten (zum Beispiel per Skript) scheitert,
wenn sie in derselben Sekunde starten (`File exists` beim Bundle-Namen in
`staging/`); einige Sekunden Abstand genuegen.

## Betrieb: Speicher, Benachrichtigungen, Uhrzeit

* **Speicher:** ein Trace braucht rund 1,8 GB je Stunde Spanne (bis 7,2 GB
  bei 4 h). `trace_retention_days` loescht Traces aus `done/` und `failed/`;
  CSVs, `meta.toml` und `run.log` bleiben. Auch nach einem abgebrochenen Job
  ist der Trace lesbar (`end_reason = "incomplete"`).
* **Benachrichtigungen:** `rigd` ruft `notify_hook` mit
  `<event> <rig> <text>` (Ereignisse `unhealthy`, `healthy`, `failures`,
  `daemon-down`). Mitgeliefert: `rig-telegram` (Token in
  `/etc/hil-energy-rig/telegram.token`, nur fuer `rigd` lesbar) und
  `rig-mail`. Einrichtung und Test in `deploy/INSTALL.md`, "Notifications".
* **Benutzer:** `deploy/add-rig-user.sh` legt Konto und Staging-Verzeichnis
  fuer Einreichende an.
* **Uhrzeit:** diese Workstation erreicht keinen NTP-Server (UDP 123 nach
  aussen gesperrt; der Gateway `192.168.202.1` antwortet, ist aber selbst
  seit 2024 nicht synchronisiert). Ohne Korrektur laeuft die Uhr davon
  (2026-10-10: 10 min vor). Wanduhrzeiten in `meta.toml`, Job-IDs und Logs
  sind dann verschoben; Messwerte nicht. Abhilfe ist ein erreichbarer
  NTP-Server (IT) oder eine Zeitquelle ueber HTTPS; die Uhr nicht waehrend
  eines laufenden Jobs stellen.

## Toolchain auf diesem Host

| Werkzeug | Version / Ort |
|----------|---------------|
| openocd  | 0.12.0+dev-gacff23f (Fork raspberrypi/openocd, Branch `rpi-common`), gebaut nach `~/.local/opt/openocd`, Symlink in `~/.local/bin`; fuer `rigd` nach `/opt/openocd` kopiert |
| arm-none-eabi-gcc | 10.3.1 (Ubuntu-Paket) -- reicht fuer Cortex-M33 / FPv5-SP-D16 |
| pico-sdk | 2.3.0 unter `~/work/pico-sdk` |
| uv       | 0.5.20 |
| nRF Connect for Desktop | 5.4.0 AppImage unter `~/.local/opt`, Start via `nrfconnect` |

Ubuntus openocd-Paket (0.11) bringt **kein** `target/rp2350.cfg` mit, das
Upstream-0.12.0 ebenfalls nicht -- deshalb der Raspberry-Pi-Fork. Der Build
brauchte `--enable-internal-jimtcl` (jimtcl kommt als Submodul mit) und
`git submodule update --init --recursive`. Gegenprobe:

    $ openocd -c "puts [find target/rp2350.cfg]; shutdown"
    /home/leo/.local/opt/openocd/bin/../share/openocd/scripts/target/rp2350.cfg

## Entwicklung: Skripte, Tests, Firmware, Release

| Datei              | Zweck |
|--------------------|-------|
| `rigd` / `rigctl` / `rig-run` | Spooler, CLI und Executor -- siehe `docs/DESIGN.md` |
| `rig-analyze`      | `channels.csv` eines fertigen Jobs aus dem gespeicherten Trace neu rechnen |
| `client/rig-remote` | Client fuer Einreichende -- siehe `client/README.md` |
| `examples/`        | Beispiel-Firmwares `rig_no_end` / `rig_no_start` (Quelle und Binaries je DUT) fuer Abbruch, lange Spannen und Start-Timeout -- siehe `examples/README.md` |
| `smoke_ppk2.py`    | PPK2-Smoke-Test; Ausgang bleibt aus, ausser mit `--power-on`. `--logic` wertet `signal 0` .. `signal 7` aus |
| `flash.py`         | `.elf` per openocd/CMSIS-DAP ueber die Probe flashen, Chip-Erkennung, `--power` |
| `uart_collect.py`  | UART-Zeilen von der Probe-Bruecke einsammeln; zeigt Banner und `!rig,start`/`!rig,end` |
| `drift.py`         | Langzeitstabilitaet: Mittelstrom, Fensterenergie, Energie je Puls fuer `--signals`, lineare Regression |
| `rig/`             | gemeinsame Module: Geraetesuche per VID/PID, PPK2 mit eigenem Fetch-Thread, UART-Protokoll, Analyse, Logging |

Logs und CSVs der Handwerkzeuge landen mit Zeitstempel in `logs/`. Die
Reihenfolge der Handwerkzeuge bei der Inbetriebnahme eines Rigs steht in
`WIRING.md` §7.

**Tests:**

    uv run pytest -q                  # ohne Hardware, inkl. Fake-Backend-End-to-End durch rigd
    rigctl selftest rig-a --runs 5    # mit Hardware

Zwei Tests brauchen `shellcheck` und werden ohne ihn uebersprungen.

**Firmware bauen** (nur fuer die Entwicklung; fuer das Deployment baut
`deploy/install.sh` selbst):

    cd firmware
    cmake -S . -B build -G Ninja -DPICO_SDK_PATH=/home/leo/work/pico-sdk
    cmake --build build
    # -> build/rig_selftest.elf (PICO_BOARD=pico; -DPICO_BOARD=pico2 fuer den RP2350)
    # Handbauten laufen ueber rigctl selftest <rig> --elf <pfad>

**Konventionen:**

* Python ausschliesslich ueber `uv` (`uv run python <skript>.py`).
* Serielle Geraete werden ueber USB-VID/PID gesucht, nie ueber `ttyACM0`:
  Probe (`2e8a:000c`) und PPK2 (`1915:c00a`) enumerieren beide als CDC-ACM.
* Der PPK2-Ausgang startet immer aus; `Ppk2Rig` schaltet ihn auf jedem
  Exit-Pfad wieder ab.
* Ergebnisformate bleiben stabil (`channels.csv` traegt die Schemanummer);
  Plots gehoeren zum jeweiligen Benchmark, nicht hierher.

**Release:** Version in `pyproject.toml` und `rig/__init__.py` bumpen (ein
Test haelt beide gleich), `uv lock`, auf `master` pushen. Der Workflow
`.github/workflows/release.yml` laesst die Tests laufen und legt dann Tag
`v<version>` und ein GitHub-Release an, falls der Tag noch fehlt. Firmware,
die `rig_marker` per FetchContent einbindet, pinnt diesen Tag.
