# Schnittstelle Firmware <-> Messrig

Vertrag zwischen einer Firmware auf dem DUT und dem Rig, Stand v0.5.0
(2026-10-09). Referenz auf der Firmware-Seite ist `firmware/rig_marker/`,
`firmware/rig_selftest.c` setzt sie ein; auf der Host-Seite `rig/uart.py`
(Records, Steuerereignisse) und `rig/run.py` (Ablauf). Design und Begruendung:
`docs/superpowers/specs/2026-10-09-uart-control-generic-rig-design.md`.

Das Rig ist generisch: es kennt keine Rollen und kein Anwendungsmodell. Die
Firmware treibt bis zu acht gleichwertige Signale, startet und beendet die
Messung ueber UART, und der Host misst Strom und Signale innerhalb dieser
Spanne. Was ein Signal bedeutet, entscheidet allein, wer die Firmware schreibt.

Firmware, die gegen eine aeltere `rig_marker` gebaut ist (spec-Zeile mit
`chan=` oder `markers=`), wird abgewiesen und muss neu gebaut werden.

## 1. Signale

`signal n` liegt auf GPIO `pin_d0 + n` (Default `pin_d0 = 2`) und am
PPK2-Logic-Kanal `Dn`. Die Namen `signal 0` .. `signal 7` vergibt der Host;
die Firmware meldet nur, welche Signale sie treibt (`signals=`, §3).

| Signal   | PPK2 | GPIO (Default) | Pico Pin |
|----------|------|----------------|----------|
| signal 0 | D0   | GP2            | 4        |
| signal 1 | D1   | GP3            | 5        |
| signal 2 | D2   | GP4            | 6        |
| signal 3 | D3   | GP5            | 7        |
| --       | --   | GND            | 8 (Masse, NICHT D4 -- nicht mitzaehlen) |
| signal 4 | D4   | GP6            | 9        |
| signal 5 | D5   | GP7            | 10       |
| signal 6 | D6   | GP8            | 11       |
| signal 7 | D7   | GP9            | 12       |
| GND      | GND  | GND            | 3        |
| VCC      | VCC  | 3V3            | 36 (Pegelreferenz, **zwingend**) |

Die tatsaechliche Verdrahtung steht je Rig in der Registry
(`/srv/rig/registry/rigs.toml`, `logic_map = { d0 = "GP2", ... }`) und wird in
jedes Ergebnis geschrieben (`meta.toml`, `[signals."signal n"]` mit `ppk2`,
`gpio`, `driven`). Verkabelung im Detail: `WIRING.md`.

Der Host misst jedes Signal gleich (`channels.csv`, §5): Flanken, vollstaendige
High-Pulse, ihre Dauer, Energie und Strom, Tastgrad, erste und letzte Flanke.

Regeln:

1. **Setzen, bevor die Aktivitaet beginnt; loeschen, nachdem sie endet.** Der
   gemessene Versatz zwischen Signalflanke und Stromsprung betraegt 30 us,
   also drei Samples.
2. **Kuerzester sinnvoller Puls: rund 500 us** (50 Samples, validiert).
   Darunter wird die Energie je Puls unzuverlaessig; die Flanken selbst sind
   auf ein Sample (10 us) genau.
3. **Eine Leitung je Aktivitaet, keine Binaerkodierung.** Der Host rechnet je
   Signal; ein Code ueber mehrere Signale waere fuer ihn Rauschen. Mehrere
   Signale im selben Takt schaltet `rig_signal_put` (ein Registerschreibzugriff,
   kein Zwischenzustand).
4. **Viele gleiche Pulse statt eines einzelnen.** `channels.csv` traegt den
   Median je Puls; Jitter und einzelne Ausreisser mitteln sich so heraus.
5. Nur aus der Hauptschleife aufrufen: auf dem RP2040 ist der Zugriff
   Lesen-Aendern-Schreiben, nicht sicher gegen eine ISR oder den zweiten Kern.

## 2. Nicht verhandelbar: Ruhe auf der Schiene

Jeder Verbraucher, der unabhaengig von der gemessenen Arbeit schaltet,
verfaelscht die Energie. Gemessen am Pico 1: die Onboard-LED zieht 2,63 mA und
verschiebt die Energie je Puls um 10,5 %. Im Trace sieht das aus wie Streuung,
ist aber eine bimodale Verteilung -- wer nur Mittelwert und
Standardabweichung anschaut, haelt es faelschlich fuer Rauschen.

* LED waehrend der Messung aus.
* **Waehrend der Spanne nicht ueber UART senden**, wenn ihre Energie zaehlt:
  die Uebertragung kostet Strom und faellt sonst in das Integral.
  `!rig,start` vor der gemessenen Arbeit senden, `!rig,end` danach.
* Peripherie, die an bleiben muss, konstant halten statt takten.

## 3. UART-Protokoll

115200 8N1 auf uart0 (GP0 = TX, GP1 = RX), zeilenweise mit `\r\n`.
Kommaseparierte Records mit einem Key als erstem Feld:

    boot,<name>,chip=<rp2040|rp2350>,sys_clk_khz=<n>,dwt_cyccnt=<yes|no>[,<extra>]
    spec,config=<id>,signals=<n>|<n>|...[,<extra>]
    err,signals,<pin_d0|long>                   statt spec, wenn die Konfiguration ungueltig ist
    !rig,start                                   Messung starten
    !rig,end                                     Messung beenden

* **Jeder Record der Bibliothek beginnt mit `\r\n`** (boot, spec, err und die
  Steuerzeilen). Das beendet jede angefangene Zeile -- ein `printf` der
  Anwendung ohne Zeilenende, eine vom SWD-Halt abgeschnittene Zeile, ein
  Muellbyte beim Einschalten --, so steht jeder Record auf einer eigenen Zeile.
  Der Host ignoriert leere Zeilen.
* `signals=` listet die Signale, die die Firmware treibt, z. B. `0|1|4`;
  `none` fuer eine reine Strommessung. Namen werden nie uebertragen.
* `config=` ist Pflicht und muss dem `config_id` des Manifests entsprechen
  (eine spec-Zeile ohne `config=` bricht den Job ab), `chip` der `dut`
  des Rigs und `sys_clk_khz` dem Nenntakt des Chips (150 MHz RP2350,
  125 MHz RP2040); jedes Signal aus `signals=` muss in der Registry verdrahtet
  sein. Sonst bricht rig-run den Job ab -- das Manifest ist die Behauptung des
  Einreichers, das Banner die Selbstauskunft der geflashten Firmware.
* `err,signals,<grund>` statt der spec-Zeile: `pin_d0` (ausserhalb 2..22:
  GP0/GP1 sind die UART, signal 7 darf nicht hinter GP29 liegen), `long`
  (`config_id` zu lang: die Zeile wuerde `signals=` verlieren). Andere Gruende
  gibt es nicht: `signals` ist eine 8-Bit-Maske, eine ungueltige Signalnummer
  ist nicht darstellbar. Kein Pin wird getrieben, der Host bricht den Job ab.
* Eine spec-Zeile mit `chan=` / `markers=` und ohne `signals=` stammt von einer
  aelteren `rig_marker`: "firmware built against an older rig_marker; rebuild".
* Jeder Schluessel steht in `boot` und in `spec` hoechstens einmal. Ein
  doppelter Schluessel (etwa `signals=none` aus `extra_spec` hinter dem
  `signals=` der Bibliothek) bricht den Job ab: sonst gaelte der letzte Wert.
* Alle uebrigen Zeilen sind Ausgabe der Anwendung. Der Host-Parser ist
  tolerant: unbekannte Zeilen werden mitgeschrieben (`uart.csv`), nie
  verworfen, Steuerzeichen gefiltert.
* Vorbehalten sind nur Zeilen mit `!rig,`. Eine `boot`-Zeile zaehlt nur in
  der Form des Records (`boot,<name>,...,chip=<c>,sys_clk_khz=<zahl>,...`),
  `spec,...` und `err,signals,...` nur als erste solche Zeile nach einer
  frischen `boot`-Zeile. `rig_init` sendet `boot` und `spec` direkt
  hintereinander, eine Anwendung kann nicht dazwischen schreiben. Gewoehnliche
  Ausgabe der Anwendung sind daher `boot,stage2` und `err,i2c,nack` (nie die
  Form eines Records) sowie `spec,sensor=ok` oder eine zweite spec-Zeile,
  solange sie nicht die erste solche Zeile nach einer frischen `boot`-Zeile
  sind.

### 3.1 Steuerereignisse

Eine Zeile ist genau dann ein Steuerereignis, wenn sie nach dem Bereinigen
(Steuerzeichen entfernt, Leerraum an den Enden abgeschnitten) **exakt**
`!rig,start` oder `!rig,end` lautet. Die Erkennung laeuft vor dem toleranten
Parser. Alles andere ist gewoehnliche Ausgabe, wird mitgeschrieben und hat
keine Wirkung:

| Zeile | Wirkung |
|---|---|
| `!rig,start`, `  !rig,start  ` | Steuerereignis `start` |
| `!rig,end` | Steuerereignis `end` |
| `x!rig,start`, `!rig,start,1`, `!rig,started`, `!RIG,START`, `log: !rig,end` | keine (Ausgabe) |

Zeilen, die mit `!rig,` beginnen, sind der Bibliothek vorbehalten; eine
Anwendung schreibt sie nicht selbst, ausser sie will genau dieses Ereignis.

Was der Host mit einem Ereignis macht, haengt vom Zeitpunkt ab:

| Situation | Wirkung |
|---|---|
| Zeile empfangen, bevor rig-run flasht (altes Image, Reste im CDC-Puffer) | nur mitgeschrieben (Phase `preflash`), nie ausgewertet |
| Steuerwort nach dem Flashen, aber vor einer frischen `boot`-Zeile | ignoriert |
| `start` nach frischem, gueltigem Banner | Messung beginnt |
| `start` nach `boot`, aber vor der gueltigen `spec` | Job scheitert: "start before a valid spec line" |
| `end` vor `start` | Job scheitert: "end before start" |
| zweites `start` waehrend der Messung | ignoriert, Warnung |
| `end` waehrend der Messung | Messung endet, `end_reason = "end"` |
| `boot`-Record waehrend der Messung (DUT-Reset) | Warnung, Messung laeuft weiter, neues Banner wird geprueft |
| `start = "boot"`: jedes `start` | ignoriert, die Messung beginnt beim Einschalten |
| `start = "boot"`: spec-Zeile des gemessenen Boots mit Zeitstempel nach Einschalten + 5 s | nicht geprueft (`ignored:after BOOT_BANNER_S`), Job scheitert am fehlenden Banner |
| alles nach dem Ende | nur `uart.csv` (Phase `post`) |

Jedes Ereignis steht mit Zeit, Phase und Wirkung in `uart.csv` (Spalte
`event`) und, bis 100 Stueck, in `meta.toml` (`[[events]]`).

## 4. Firmware-API (`firmware/rig_marker/`)

```c
typedef struct {
    const char *name, *config_id, *extra_boot, *extra_spec;
    uint32_t    sys_clk_khz;
    uint8_t     pin_d0;          /* signal n = GPIO pin_d0 + n = PPK2 Dn; 2..22 */
    uint8_t     signals;         /* bit n: firmware drives signal n; default 0xFF */
} rig_config_t;

void rig_init(const rig_config_t *cfg);           /* clock, UART, boot + spec lines, GPIOs low */
void rig_signal_set(uint8_t n, int level);        /* one signal */
void rig_signal_put(uint8_t mask, uint8_t value); /* several, ONE register write */
void rig_measure_start(void);                     /* emits \r\n!rig,start\r\n, once */
void rig_measure_end(void);                       /* emits \r\n!rig,end\r\n, once, only after start */
const char *rig_chip_name(void);
```

* `rig_init` setzt den Takt (wenn `sys_clk_khz != 0`), oeffnet die UART,
  sendet `boot` und `spec` und schaltet nur die GPIOs der Bits in `signals`
  als Ausgang, low. Bits ausserhalb der Maske blendet `rig_signal_set/put` aus:
  Pins, die die Anwendung anders nutzt, fasst die Bibliothek nie an.
* `rig_measure_start()` und `rig_measure_end()` senden je hoechstens einmal;
  ein zweites `start` oder ein `end` vor `start` sendet nichts. Der Host
  behandelt beide Faelle trotzdem (§3.1), weil eine Anwendung die Woerter auch
  selbst schreiben kann.
* Auch Firmware fuer `start = "boot"` (§5) ruft erst `rig_measure_start()`
  und dann `rig_measure_end()`: der Host ignoriert das `start`, aber ohne
  vorheriges `rig_measure_start()` sendet `rig_measure_end()` nichts, und die
  Spanne laeuft bis `max_duration_s`.
* `extra_boot` / `extra_spec`: optionale `key=value,...`, an die Zeile
  angehaengt; ohne CR/LF, ohne die Schluessel der Bibliothek (`chip`,
  `sys_clk_khz`, `dwt_cyccnt` bzw. `config`, `signals`) und ohne doppelte
  Schluessel: der Host weist ein Banner mit doppeltem Schluessel ab (§3).

Beispiel: zwei Signale, Messung um die eigentliche Arbeit.

```c
#include "rig_marker.h"

int main(void) {
    rig_config_t cfg = {
        .name = "my_benchmark", .config_id = "my_benchmark",
        .sys_clk_khz = 150000, .pin_d0 = 2,
        .signals = 0x03,                          /* signal 0 und signal 1 */
    };
    rig_init(&cfg);
    prepare();                                    /* nicht gemessen */
    rig_measure_start();
    for (int i = 0; i < 100; i++) {
        rig_signal_set(0, 1); load(); rig_signal_set(0, 0);
        rig_signal_set(1, 1); compute(); rig_signal_set(1, 0);
    }
    rig_measure_end();
    for (;;) { }                                  /* danach nichts Gemessenes mehr */
}
```

## 5. Job: Manifest, Ablauf, Ergebnisse

Ein Bundle ist ein Verzeichnis mit `manifest.toml` und dem `.elf`, das es
nennt:

```toml
[firmware]
elf       = "firmware.elf"
git_sha   = "…"
config_id = "my_benchmark"          # muss der spec-Zeile entsprechen

[rig]
dut = "rp2350"
# rig_id = "rig-b"                 # optional: ein bestimmtes Rig

[measurement]
max_duration_s = 120     # Pflicht, Zahl in [0.00001, 14400]; Obergrenze ab Messbeginn
timeout_s      = 60      # Pflicht, ganze Zahl in (0, 3600]; rig-run-Start bis Messbeginn
# start        = "uart"  # optional: "uart" (Default) | "boot"
```

Schluessel frueherer Versionen (`repeats`, `seconds_per_repeat`, `profile`,
`n_steps`) und jeder unbekannte Schluessel in `[measurement]` werden mit einer
Meldung abgewiesen. Die Spanne umfasst hoechstens `floor(max_duration_s *
100 000)` Samples, ist also nie laenger als `max_duration_s`; weniger als
eine Sample-Periode (`0.00001` s) wird abgewiesen.

Ablauf mit `start = "uart"`: Versorgung an, Chip erkennen, flashen, die
Firmware bootet und sendet `boot`/`spec`, dann `!rig,start` -- ab hier wird
gemessen. Die Messung endet mit `!rig,end` oder nach `max_duration_s`
(sample-genau), je nachdem, was zuerst kommt. `timeout_s` deckt alles bis zum
Messbeginn ab (Versorgung, Flashen, Booten, Warten auf `start`); kommt bis
dahin kein `start`, scheitert der Job. Danach ist das DUT stromlos und das Rig
frei.

Mit `start = "boot"` prueft rig-run nach dem Flashen zuerst das Banner des
ungemessenen Laufs, schaltet dann aus und wieder ein; die Messung beginnt beim
Einschalten, der Bootvorgang ist Teil der Spanne. Das Banner dieses Laufs muss
binnen 5 s kommen; es zaehlt der Zeitstempel der spec-Zeile, nicht wann sie
gelesen wurde. `!rig,start` wird ignoriert, `!rig,end` beendet die Messung;
die Firmware ruft trotzdem erst `rig_measure_start()`, sonst sendet
`rig_measure_end()` nichts (§4).

Ergebnisse unter `<job>/results/`:

| Datei | Inhalt |
|---|---|
| `trace_current_uA.npy`, `trace_bits.npy` | die Spanne: float32 uA und uint8-Bits (Bit n = `signal n`), 100 kS/s |
| `channels.csv` | Schema 2, je Zeile `signal 0` .. `signal 7` und `total` |
| `uart.csv` | `phase,t,line,event`; Phasen `preflash`, `pre`, `measure`, `post` |
| `meta.toml` | Herkunft, `start_mode`, `end_reason`, `job_status`, `measurement_start/_end`, `duration_s`, `energy_uJ`, `i_mean_uA`, `stream_gap_ms`, Ereignisse |
| `run.log` | Log des Laufs |

`channels.csv`: `schema, signal, driven, edges, n_high, t_high_us,
t_high_total_us, e_high_uJ, e_high_total_uJ, i_high_uA, duty_pct,
t_first_rise_us, t_last_fall_us, e_high_median_approx` (letzte Spalte).
Zeiten relativ zum Messbeginn; `t_high_us` / `e_high_uJ` sind Mediane ueber
die vollstaendigen High-Pulse (an den Raendern der Spanne angeschnittene
zaehlen nicht). Zeile `total`: `e_high_total_uJ` = Energie der Spanne,
`t_high_total_us` = Dauer, `i_high_uA` = mittlerer Strom. Ein getriebenes
Signal ohne Flanken ist ein Hinweis, kein Fehler. Die Energie ist
`3,3 V * Summe(I) * 10 us`.

Die Mediane der Pulsdauer sind immer exakt. Der Energie-Median ist exakt bis
10^7 High-Pulse je Signal; darueber wechselt das Signal auf ein
logarithmisches Histogramm (64 Bins je Dekade, 1e-6 .. 1e9 uJ, Speicher je
Signal begrenzt), sein `e_high_uJ` ist dann auf eine Bin-Breite (rund
3,7 %) genau und `e_high_median_approx = yes` (sonst `no`). Das Histogramm
klemmt Mediane unter 1e-6 uJ auf 0. Summen und Dauern bleiben in beiden
Faellen exakt.

## 6. Zeitbasis und Genauigkeit

Der PPK2 samplet fest mit 100 kS/s und liefert keine Zeitstempel je Sample.
Der Host stempelt jeden gelesenen Rohblock des PPK2 und jede UART-Zeile mit
derselben monotonen Uhr. Aus den Bloecken schaetzt er den Versatz des
Sample-Stroms (untere Huelle ueber +-2 s um das Ereignis: jedes Sample wurde
vor dem Lesen erfasst) und rechnet die Empfangszeit eines Steuerereignisses,
abzueglich der Uebertragungszeit der Zeile (~1,1 ms bei 115200 Bd), in einen
Sample-Index um. Der Schnitt wartet, bis dieses Sample angekommen ist; nur
wenn das nicht binnen 1 s gelingt, wird geklemmt (`start_cut_clamped_ms` /
`end_cut_clamped_ms` in `meta.toml`, `rigctl check` meldet es).

**Fehlerbudget eines UART-Schnitts (zweiseitig):**

| Anteil | Richtung | Groessenordnung |
|---|---|---|
| CDC-Latenz der Probe fuer die Zeile | Schnitt zu spaet | typ. 1..10 ms |
| minimale Lese-Latenz des PPK2, in der Huelle enthalten | Schnitt zu frueh | wenige ms |
| Restfehler aus der Granularitaet der Rohblocks | beide | wenige ms |
| Drift PPK2 gegen Host im Fenster | beide | <= 100 ppm * 2 s = 0,2 ms |

Erwartet: einige Millisekunden. Gemessen wird mit dem Selbsttest (RP2040 und
RP2350): er hebt seine erste Flanke genau 50 ms nach `!rig,start`
und sendet `!rig,end` genau 50 ms nach seiner letzten Flanke; `rigctl
selftest` leitet daraus die Schnittfehler ab und scheitert ausserhalb von
+-20 ms:

    sync_start_error_ms = 50 - t_first_rise_ms
    sync_end_error_ms   = (duration_ms - t_last_fall_ms) - 50

`t_first_rise_ms` ist die frueheste erste, `t_last_fall_ms` die spaeteste
letzte Flanke ueber alle Signale (`channels.csv`), `duration_ms` die Dauer der
Spanne. Positiv heisst: der Schnitt liegt zu spaet.

**Gemessen** (2026-10-10, v0.5.0, `rigctl selftest --runs 5`, zwei Runden je
Rig, 40 Jobs, Spannen von 2 s):

| DUT | Rigs | Jobs | `sync_start_error_ms` | `sync_end_error_ms` | `stream_gap_ms` (Betrag, max.) |
|---|---|---|---|---|---|
| RP2040 | rig-a (Pico), rig-c (Pico W) | 20 | -3,2 .. -2,0 | -3,1 .. -0,2 | 0,17 |
| RP2350 | rig-b (Pico 2), rig-d (Pico 2 W) | 20 | -3,1 .. -1,9 | -3,1 .. -0,1 | 0,06 |

Beide Schnitte liegen also 0,1 bis 3,2 ms zu frueh, auf beiden Chips gleich
und weit innerhalb von +-20 ms; kein Schnitt wurde geklemmt. Das Vorzeichen
passt zur Tabelle oben: die minimale Lese-Latenz des PPK2 (Schnitt zu frueh)
ueberwiegt die CDC-Latenz der Probe.

Ueber lange Spannen (3900 s, `examples/rig_no_end`, rig-a und rig-b) lag
`stream_gap_ms` bei -25 und -37 ms, also 6 bis 9 ppm -- Uhrendrift zwischen
PPK2 und Host, kein Sample-Verlust: alle 39 000 Pulse wurden gezaehlt, und die
letzte Flanke lag innerhalb von etwa 1 ppm dort, wo der Takt des DUT sie
erwarten laesst.

Was davon unberuehrt bleibt:

* Das Ende nach `max_duration_s` ist sample-genau.
* Flanken innerhalb der Spanne sind sample-genau (10 us); der UART-Schnitt
  betrifft nur die Summen der Spanne (Energie, Dauer, Zeile `total`).
* Wer eine sample-genaue Spanne braucht, treibt ein eigenes Signal fuer die
  Dauer der Arbeit und wertet dessen Flanken aus (`channels.csv`). Ein Signal
  dafuer ist nicht reserviert.

Verlorene Samples (USB) erhoehen den Versatz: `meta.toml` traegt
`stream_gap_ms` (Versatz am Ende minus Versatz am Anfang, mit Vorzeichen;
der Versatz am Ende gilt zum Zeitpunkt des Endschnitts),
`rigctl check` scheitert, wenn `|stream_gap_ms|` mehr als
`max(20 ms, 100 ppm * Dauer)` betraegt, und ebenso, wenn die Spanne von der
Wanduhr-Notbremse (`max_duration_s + 2 s`) beendet wurde
(`ended_by_wall_clock = true`: der Sample-Strom hat Samples verloren). Luecken
unter einigen Millisekunden sind so nicht aufloesbar.
Der Versatz am Ende ist das untere Minimum ueber `±SYNC_WINDOW_S` (2 s) um den
Endschnitt: ein Sample-Verlust in etwa dem letzten Fenster vor dem Endschnitt
(und bei der Wanduhr-Notbremse) wird dadurch unterschaetzt, `stream_gap_ms` ist
dort nur eine untere Schranke.

## 7. DWT-Zyklenzaehler

Die Firmware meldet im Boot-Banner, ob der Zyklenzaehler laeuft
(`dwt_cyccnt=`). Auf dem **RP2350 verfuegbar und verlaesslich**, direkt aus
dem laufenden Chip gelesen:

    DWT_CTRL = 0x40000001   NOCYCCNT (Bit 25) = 0, CYCCNTENA (Bit 0) = 1

Quervergleich gegen die PPK2-Signale: 7502524 Zyklen auf 50017 us ergeben
150,00 MHz, exakt den gemeldeten Systemtakt. Puls- und DWT-Dauer weichen um
**0,0060 %** voneinander ab -- zwei unabhaengige Zeitbasen, die sich
bestaetigen.

Aktivierung:

    DEMCR    |= (1 << 24);   /* TRCENA    */
    DWT_CTRL |= (1 << 0);    /* CYCCNTENA */
    DWT_CYCCNT = 0;

Adressen statt CMSIS-Struktur verwenden (0xE000EDFC, 0xE0001000, 0xE0001004):
die DWT-Definitionen unterscheiden sich zwischen ARMv6-M und ARMv8-M, die
Adressen nicht.

**Offen: der RP2040.** ARMv6-M sieht architektonisch keinen Zyklenzaehler vor,
gemessen ist das hier aber nicht. Faellt `dwt_cyccnt=no` aus, braucht eine
Zyklenmessung auf dem RP2040 eine andere Quelle -- SysTick oder den
Systemtimer.
