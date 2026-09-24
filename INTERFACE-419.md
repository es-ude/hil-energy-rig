# Schnittstelle Firmware <-> Messrig (Entwurf fuer es-ude/OnDeviceTraining#419)

Dieser Entwurf ist nicht ausgedacht, sondern gegen eine laufende
Implementierung ausgemessen: `firmware/rig_marker/` ist die Referenz auf der
Firmware-Seite, `firmware/rig_selftest.c` setzt sie ein, die Host-Auswertung
in `rig/profiles/train_steps/analysis.py` (rig-run, Profil `train_steps`) loest ihn mit 0,00 % Abweichung bei den
Phasendauern auf. Stand 2026-09-06, DUT Raspberry Pi Pico 2 (RP2350).

## 1. Kanaele D0..D7

Acht gleichwertige Kanaele: Dn liegt auf GPIO `pin_d0 + n` (Default GP2,
also GP2..GP9 auf Pin 4..7 und 9..12; Pin 8 ist GND). Welcher Kanal was
bedeutet, sagt die Firmware in der spec-Zeile (`chan=`, §3); der Rig-Kern
misst jeden Kanal gleich (`channels.csv`), das Profil `train_steps` wertet
seine vier Rollen aus:

| Pico Pin | GPIO | PPK2 | Rolle (Default) |
|----------|------|------|----------|
| 4  | GP2 | D0 | `window`: high, solange N Trainingsschritte laufen |
| 5  | GP3 | D1 | `forward` |
| 6  | GP4 | D2 | `backward` |
| 7  | GP5 | D3 | `optim` |
| 9..12 | GP6..GP9 | D4..D7 | frei: eigene Kanaele ueber `cfg.chan_names[n]` |
| 3  | GND | GND | |
| 36 | 3V3 | VCC | Pegelreferenz, **zwingend** |

`rig_init` belegt alle acht GPIOs als Ausgang, low. Jede Rolle kann auf jedem
Kanal liegen (`d_window` usw.); alle Kanaele laufen ueber denselben
maskierten Registerschreibzugriff (`rig_chan_set`, `rig_chan_put` fuer
mehrere im selben Takt). Nur aus der Hauptschleife aufrufen: auf dem RP2040
ist der Zugriff Lesen-Aendern-Schreiben.

Regeln:

1. **Eine Leitung je Phase, keine Binaerkodierung.** `rig_chan_put` kann
   mehrere Kanaele im selben Takt schalten, eine Phantomphase am Uebergang
   gibt es damit nicht mehr. Die Regel bleibt trotzdem: der Host rechnet je
   Kanal (Dauer, Energie, Anzahl), ein Code ueber mehrere Kanaele waere fuer
   ihn nur Rauschen.
2. **Marker setzen, bevor die Phase beginnt; loeschen, nachdem sie endet.**
   Der gemessene Versatz zwischen Marker-Flanke und Stromsprung betraegt
   30 us, also drei Samples.
3. **Kuerzeste sinnvolle Phase: rund 500 us.** Das sind 50 Samples und ist
   validiert. Darunter wird die Energie je Phase unzuverlaessig.
4. **N identische Schritte je Fenster.** Marker-Jitter und Sample-Verluste
   amortisieren sich ueber N. Der Host teilt durch das N aus der UART-Zeile.

## 2. Nicht verhandelbar: Ruhe auf der Schiene

Jeder Verbraucher, der unabhaengig von den Messfenstern schaltet, verfaelscht
die mJ/Step. Gemessen am Pico 1: die Onboard-LED zieht 2,63 mA und verschiebt
die Energie je Fenster um 10,5 %. Im Trace sieht das aus wie Streuung, ist
aber eine bimodale Verteilung -- wer nur Mittelwert und Standardabweichung
anschaut, haelt es faelschlich fuer Rauschen.

* LED waehrend der Messung aus.
* **UART erst NACH dem Fenster senden**, nie waehrend. Die Uebertragung
  kostet Strom und faellt sonst in das gemessene Integral.
* Peripherie, die an bleiben muss, konstant halten statt takten.

## 3. UART-Protokoll

115200 8N1 auf uart0 (GP0 = TX, GP1 = RX), zeilenweise, `\r\n`.
Kommaseparierte Records mit einem Key als erstem Feld. Der Host-Parser ist
tolerant: unbekannte Keys werden geloggt statt verworfen, Steuerzeichen
gefiltert.

    boot,<name>,chip=<rp2040|rp2350>,sys_clk_khz=<n>,dwt_cyccnt=<yes|no>[,<extra>]
    spec,steps_per_window=<N>,batch=<B>,config=<id>,chan=D<n>:<name>|...[,<extra>]
    err,chan,<pin_d0|range|dup|name>          statt spec, wenn die Kanalbelegung ungueltig ist
    win,<nr>,<steps>,<us>,<cyc>,fwd_cyc=<n>,bwd_cyc=<n>,opt_cyc=<n>,epoch=<e>,step=<s>,loss=<f>[,<extra>]

`chan=` listet jeden benannten Kanal: die vier Rollen und die Namen aus
`chan_names` (Muster `[A-Za-z][A-Za-z0-9_-]{0,15}`, jeder Kanal und Name
hoechstens einmal). Es steht vor den Extras, damit eine zu lange Zeile die
Extras verliert und nie die Kanalbelegung. Firmware vor v0.3.0 sendet
`markers=` am Zeilenende; der Host liest beides. Bei ungueltiger Belegung
kommt `err,chan,<grund>` statt der spec-Zeile, kein Pin wird getrieben, der
Host bricht ab.

`win` wird je Messfenster genau einmal gesendet, in der Idle-Phase danach.
Die vier Positionsfelder sind seit 2026-09-01 unveraendert; alles danach sind
`key=value`-Felder, die der Host nach Namen liest. `<us>` ist die Dauer des
Messfensters in Mikrosekunden, gemessen in der Zeitbasis der Firmware -- die
zweite, vom PPK2 unabhaengige Uhr, gegen die der Host die Markerdauer prueft
(`uart_dt_pct`). `<cyc>` sind die Zyklen des ganzen Fensters,
`fwd_cyc`/`bwd_cyc`/`opt_cyc` die Summen je Phase ueber das Fenster (Forward
und Backward kommen `steps*batch` mal vor, Optimizer `steps` mal), `loss` ist
der mittlere Verlust des Fensters (`nan`, wenn es keinen gibt). `<extra>` sind
weitere `key=value`-Felder der Firmware (`rig_window_end_ex`): hoechstens
80 Byte, ohne CR/LF, ohne die festen Keys. Vereinbart ist
`acc=<treffer>/<n>`, die Trainingsgenauigkeit ueber die `steps*batch`
Samples des Fensters (argmax gegen Label); nur diese Form, eine nackte Zahl
verwirft der Host. Er schreibt sie als `acc_first`/`acc_last` je Repeat in
`meta.toml`, analog zu `loss_first`/`loss_last`; `rigctl check` bewertet sie
nicht (bei 8 Samples je Fenster zu grob). `batch` ist Teil des Vertrags: der Host prueft die Vorkommen je Phase dagegen
(`rigctl check`). `config` muss dem `config_id` des Manifests
entsprechen, sonst bricht rig-run ab.

`firmware/rig_marker/` implementiert das alles; eine Firmware ruft
`rig_init`, `rig_window_begin/end` (oder `rig_window_end_ex(loss, "acc=6/8")`),
`rig_phase_begin/end`, fuer eigene Kanaele `rig_chan_set/put`.

## 4. DWT-Zyklenzaehler

Auf dem **RP2350 verfuegbar und verlaesslich**, direkt aus dem laufenden Chip
gelesen:

    DWT_CTRL = 0x40000001   NOCYCCNT (Bit 25) = 0, CYCCNTENA (Bit 0) = 1

Quervergleich gegen die PPK2-Marker: 7502524 Zyklen auf 50017 us ergeben
150,00 MHz, exakt den gemeldeten Systemtakt. Marker-Dauer und DWT-Dauer
weichen um **0,0060 %** voneinander ab -- zwei unabhaengige Zeitbasen, die
sich bestaetigen.

Aktivierung:

    DEMCR    |= (1 << 24);   /* TRCENA    */
    DWT_CTRL |= (1 << 0);    /* CYCCNTENA */
    DWT_CYCCNT = 0;

Adressen statt CMSIS-Struktur verwenden (0xE000EDFC, 0xE0001000, 0xE0001004):
die DWT-Definitionen unterscheiden sich zwischen ARMv6-M und ARMv8-M, die
Adressen nicht.

**Offen: der RP2040.** ARMv6-M sieht architektonisch keinen Zyklenzaehler vor,
gemessen ist das hier aber nicht. Die Selbsttest-Firmware meldet den Befund
als `dwt_cyccnt=` im Boot-Banner; sobald ein Pico 1 am Rig haengt, steht die
Antwort da. Faellt sie negativ aus, braucht der Zyklen-Benchmark auf RP2040
eine andere Quelle -- SysTick oder den Systemtimer.

## 5. Was der Host daraus macht

Je Messfenster:

    E_fenster = 3,3 V * integral(I dt) zwischen den D0-Flanken
    E_step    = E_fenster / N
    E_phase   = dasselbe zwischen den Flanken von D1/D2/D3

Validiert am 2026-09-01: Energiebilanz je Fenster 3,0874 mJ gesamt gegen
3,0870 mJ Summe der Phasen, also 0,01 % nicht zugeordnet.

Es wird **jedes** Vorkommen gezaehlt, auch das erste und das letzte im
Fenster: der Host nimmt beim Phasen-Split je ein Sample Kontext auf beiden
Seiten, damit auch die randnahen Flankenpaare vollstaendig sind. Je Fenster
sind das Forward und Backward `steps * batch` mal, Optimizer `steps` mal --
genau die Zahlen, gegen die `rigctl check` die Vorkommen prueft; eine
Abweichung um eins ist ein Fehler, keine Randerscheinung. Fuer mJ/Step ist
nicht die Summe, sondern der **Median je Vorkommen** die richtige Groesse.

Entscheidungen fallen **nur auf dem Aggregat** ueber mindestens 10
Wiederholungen je Messpunkt, nie auf einer einzelnen Wiederholung.
