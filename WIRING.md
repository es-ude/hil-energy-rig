# Verkabelung des Energie-Messrigs

Quellen (nachgeschlagen, nicht geraten):

* Raspberry Pi 3-pin Debug Connector Specification, RP-003139-SP-4
* Raspberry Pi Debug Probe Documentation (Kabelfarben am U-Stecker)
* Raspberry Pi Pico 2 Datasheet RP-008299-DS, Figure 2 (Pinout) / Abschnitt
  "Mechanical specification"

```
PC --USB-- Debug Probe --SWD(JST-SH "D")--\
                        --UART("U")-------> Pico   <--3V3 Pin36-- PPK2 --USB-- PC
                                                  \--GP2..GP9---> PPK2 Logic D0..D7
                        USB-Buchse des Pico bleibt LEER
```

## 0. Ausgangszustand

* PPK2-Ausgang aus (Default nach dem Einstecken; die Skripte erzwingen ihn
  zusaetzlich beim Start).
* USB-Buchse des Pico leer und bleibt es. Sonst speist VBUS ueber den Onboard-
  SMPS zurueck und die Strommessung ist wertlos.
* Fabrikneuer PPK2: erst Firmware aktualisieren. Ein PPK2 ab Werk meldet sich
  mit bcdDevice 1.00 und nur einem CDC-Interface und startet bei JEDEM
  Schliessen seines seriellen Ports neu (1 s vom Bus weg) -- rigd oeffnet und
  schliesst den Port bei jedem Health-Check, jeder Job scheitert. Abhilfe:
  nRF Connect for Desktop -> Power Profiler -> Geraet waehlen, das angebotene
  Firmware-Update annehmen, App schliessen (sie haelt den Port sonst offen).
  Danach bcdDevice 3.05, zwei CDC-Interfaces (/dev/rig/ppk2-<serial>-meas und
  -aux) und kein Reset mehr beim Schliessen. Beobachtet 2026-09-15 an
  D1B1D4A83E57. Das USB-Kabel gehoert in die Buchse "USB DATA/POWER",
  "USB POWER ONLY" enumeriert nie.

## 1. SWD -- Probe "D" an Pico 2 "DEBUG"

Das 3-polige JST-SH-Kabel aus dem Probe-Karton, beidseitig gesteckt. Der
Stecker ist gekeyt, es gibt nur eine Orientierung -- hier ist nichts zu
entscheiden. Das gilt fuer Pico 2, Pico 2 W, Pico H und Pico WH. Ein Pico
ohne H und ein Pico W haben statt des Steckers drei Loetpads (DEBUG: SWCLK /
GND / SWDIO); dort Stiftleiste einloeten und das Einzeladern-Kabel aus dem
Probe-Karton nach der Tabelle unten stecken -- ohne Keying, also Siebdruck
lesen.

Belegung laut Spec (nur zur Kontrolle, falls Einzeladern verwendet werden):

| Pin | UART-Signal | Serial-Debug-Signal   |
|-----|-------------|-----------------------|
| 1   | RX          | SC  (SWCLK)           |
| 2   | GND         | GND                   |
| 3   | TX          | SD  (SWDIO, bidir.)   |

Der Pico-2-DEBUG-Connector sitzt an der Unterkante des Boards (Siebdruck auf
der Rueckseite: SWDIO / GND / SWCLK).

## 2. UART -- Probe "U" an Pico 2 GP0/GP1

Kabelfarben am U-Stecker laut offizieller Probe-Doku:

| Farbe   | Signal an der Probe          | geht an          |
|---------|------------------------------|------------------|
| Orange  | TX/SC  (Ausgang der Probe)   | GP1 = Pin 2 (UART0 RX) |
| Schwarz | GND                          | GND = Pin 3      |
| Gelb    | RX/SD  (Eingang der Probe)   | GP0 = Pin 1 (UART0 TX) |

Merksatz aus der Doku: "Debug Probe RX connected to Pico TX pin" und
"Debug Probe TX connected to Pico RX pin" -- also gekreuzt.

Die Firmware nutzt uart0 auf GP0/GP1 mit 115200 8N1.

## 3. Versorgung -- PPK2 Source Meter an 3V3

| PPK2                | Pico 2                   |
|---------------------|--------------------------|
| VOUT (Source Meter) | Pin 36 = 3V3(OUT)        |
| GND                 | Pin 38 = GND             |

Das umgeht den Onboard-SMPS und misst nur MCU + Flash (bei den W-Boards
zusaetzlich den ruhenden CYW43).

Zwei Anmerkungen dazu:

* Der Onboard-SMPS ist in dieser Konfiguration von selbst aus: 3V3_EN
  (Pin 37) haengt ueber 100 kOhm an VSYS, und VSYS ist ohne USB spannungslos.
  Wer ganz sicher gehen will, bruecket Pin 37 (3V3_EN) zusaetzlich auf GND --
  ein Jumper, der den Regler hart abschaltet. Empfohlen, aber nicht zwingend.
* Das Datenblatt beschreibt Pin 36 als Ausgang. Rueckwaertsspeisen ist die
  ueblich genutzte Methode fuer Low-Power-Messungen an Pico-Boards, aber
  offiziell nicht dokumentiert. Deshalb: erst verkabeln, dann Spannung an --
  nie umgekehrt.

## 4. Marker -- GP2..GP9 an PPK2 Logic Port D0..D7

| Pico          | PPK2 Logic Port | Bedeutung (rig_marker-Default)  |
|---------------|-----------------|---------------------------------|
| Pin 4  = GP2  | D0              | window                          |
| Pin 5  = GP3  | D1              | forward                         |
| Pin 6  = GP4  | D2              | backward                        |
| Pin 7  = GP5  | D3              | optim                           |
| Pin 8  = GND  | --              | Masse, NICHT D4 -- nicht mitzaehlen |
| Pin 9  = GP6  | D4              | frei (Selbsttest: s4)           |
| Pin 10 = GP7  | D5              | frei (Selbsttest: s5)           |
| Pin 11 = GP8  | D6              | frei (Selbsttest: s6)           |
| Pin 12 = GP9  | D7              | frei (Selbsttest: s7)           |
| Pin 3  = GND  | GND             |                                 |
| Pin 36 = 3V3  | VCC             |                                 |

Seit dem 2026-09-15 sind alle vier Rigs so verdrahtet (Registry `wiring = 1`).
Abnahme: `rigctl selftest <rig>` prueft in einem Lauf alle acht Kanaele;
D4..D7 tragen je eine eigene Pulsbreite (1/2/3/4 ms) mit gemeinsamer
Flanke, ein vertauschter oder toter Draht faellt auf (seit v0.3.0; davor
getrennt mit `--hi`). Die Spalte "Bedeutung" ist die Default-Belegung von
`rig_marker`; die Firmware kann jede Rolle auf jeden Kanal legen.

Die Pin-Reihenfolge am Logic-Port steht im Siebdruck direkt neben dem
Stecker auf dem PPK2 -- vor dem Stecken ablesen.

**Die VCC-Bruecke ist zwingend**, nicht optional. Am 2026-09-01 gemessen:
ohne sie liest D0 eine feste 1, und zwar auch dann, wenn das DUT komplett
spannungslos ist und GP2 garantiert auf 0 V liegt. Der VCC-Pin setzt die
Pegelreferenz der Eingangsstufe; ohne ihn folgt der Kanal dem Pin nicht.
Mit Bruecke: 50,3 % High-Anteil bei 10 Hz, wie von der Firmware ausgegeben.

VCC des Logic-Ports und VOUT des Source Meters liegen beide auf Pin 36 --
das ist kein Konflikt, sondern derselbe elektrische Knoten. VCC ist ein
Referenz-Eingang, kein zweiter Versorgungsausgang. Anzapfen laesst sich der
Knoten an Pin 36, an der VOUT-Klemme des PPK2 oder mitten auf dem Draht.
NICHT geeignet: Pin 35 (ADC_VREF) -- der haengt ueber 201 Ohm an derselben
Schiene, sobald Strom fliesst stimmt die Referenz nicht mehr.

## 5. Gemeinsame Masse

Probe, Pico und PPK2 muessen dieselbe Masse sehen. Das ist erfuellt ueber:

* Pin 2 des D-Steckers (SWD-Masse, Probe <-> Pico)
* die schwarze Ader des U-Steckers (UART-Masse, Probe <-> Pico)
* PPK2-GND an Pico Pin 38
* PPK2-Logic-GND an Pico Pin 3

Beide USB-Massen (Probe und PPK2) haengen ohnehin am selben PC.

## 6. Pico W / Pico 2 W

Der CYW43 haengt an derselben 3V3-Schiene, bleibt aber stromlos: WL_REG_ON
(GP23) wird nie getrieben, der Pad-Pull-down haelt ihn im Power-down. Die
Onboard-LED sitzt am CYW43 -- W-Boards blinken beim Boot NICHT; Lebenszeichen
ist die `boot`-Zeile auf der UART. GP25 ist bei den W-Boards WL_CS; die
gemeinsame Selbsttest-Firmware (PICO_BOARD=pico bzw. pico2) schaltet ihn beim
Start kurz als "LED" -- elektrisch harmlos, CS high bei REG_ON low ist der
normale Ruhezustand des Chips. GP2..GP9 sind auf allen vier Boards frei.

## 7. Reihenfolge beim Einschalten

1. Alles verkabeln, PPK2-Ausgang aus. `<ppk2>` und `<probe>` sind die
   Seriennummern des Rigs aus `/srv/rig/registry/rigs.toml`; sobald mehr als
   ein Geraet am Bus haengt, sind `--ppk2-serial`/`--probe-serial` Pflicht.
2. `uv run python smoke_ppk2.py --ppk2-serial <ppk2>`            -> Gate 6a, Ausgang bleibt aus
3. `uv run python smoke_ppk2.py --ppk2-serial <ppk2> --power-on` -> Gate 6b, 3,3 V an
4. `uv run python flash.py --probe-serial <probe> --ppk2-serial <ppk2> --power firmware/build-<dut>/rig_selftest.elf` -> Gate 6c (Build je DUT, README "Firmware bauen")
5. `uv run python uart_collect.py --probe-serial <probe> --ppk2-serial <ppk2> --power` -> Gate 6d
6. `uv run python smoke_ppk2.py --ppk2-serial <ppk2> --power-on --logic --seconds 3` -> Gate 6e
7. `rigctl selftest <rig>` und `rigctl selftest <rig> --hi` -> Abnahme D0..D3 und D4..D7

Der Pico muss beim Flashen vom PPK2 versorgt sein -- ohne 3,3 V antwortet
das DUT nicht auf SWD.
