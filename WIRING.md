# Verkabelung des Energie-Messrigs

Quellen (nachgeschlagen, nicht geraten):

* Raspberry Pi 3-pin Debug Connector Specification, RP-003139-SP-4
* Raspberry Pi Debug Probe Documentation (Kabelfarben am U-Stecker)
* Raspberry Pi Pico 2 Datasheet RP-008299-DS, Figure 2 (Pinout) / Abschnitt
  "Mechanical specification"

```
PC --USB-- Debug Probe --SWD(JST-SH "D")--\
                        --UART("U")-------> Pico 2 <--3V3 Pin36-- PPK2 --USB-- PC
                                                  \--GP2--------> PPK2 Logic D0
                        USB-Buchse des Pico bleibt LEER
```

## 0. Ausgangszustand

* PPK2-Ausgang aus (Default nach dem Einstecken; die Skripte erzwingen ihn
  zusaetzlich beim Start).
* Pico-2-USB-Buchse leer und bleibt es. Sonst speist VBUS ueber den Onboard-
  SMPS zurueck und die Strommessung ist wertlos.

## 1. SWD -- Probe "D" an Pico 2 "DEBUG"

Das 3-polige JST-SH-Kabel aus dem Probe-Karton, beidseitig gesteckt. Der
Stecker ist gekeyt, es gibt nur eine Orientierung -- hier ist nichts zu
entscheiden.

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

Das umgeht den Onboard-SMPS und misst nur RP2350 + Flash.

Zwei Anmerkungen dazu:

* Der Onboard-SMPS ist in dieser Konfiguration von selbst aus: 3V3_EN
  (Pin 37) haengt ueber 100 kOhm an VSYS, und VSYS ist ohne USB spannungslos.
  Wer ganz sicher gehen will, bruecket Pin 37 (3V3_EN) zusaetzlich auf GND --
  ein Jumper, der den Regler hart abschaltet. Empfohlen, aber nicht zwingend.
* Das Datenblatt beschreibt Pin 36 als Ausgang. Rueckwaertsspeisen ist die
  ueblich genutzte Methode fuer Low-Power-Messungen an Pico-Boards, aber
  offiziell nicht dokumentiert. Deshalb: erst verkabeln, dann Spannung an --
  nie umgekehrt.

## 4. Marker -- GP2 an PPK2 Logic Port

| Pico          | PPK2 Logic Port |
|---------------|-----------------|
| Pin 4  = GP2  | D0              |
| Pin 3  = GND  | GND             |
| Pin 36 = 3V3  | VCC             |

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

Probe, Pico 2 und PPK2 muessen dieselbe Masse sehen. Das ist erfuellt ueber:

* Pin 2 des D-Steckers (SWD-Masse, Probe <-> Pico)
* die schwarze Ader des U-Steckers (UART-Masse, Probe <-> Pico)
* PPK2-GND an Pico Pin 38
* PPK2-Logic-GND an Pico Pin 3

Beide USB-Massen (Probe und PPK2) haengen ohnehin am selben PC.

## 6. Reihenfolge beim Einschalten

1. Alles verkabeln, PPK2-Ausgang aus.
2. `uv run python smoke_ppk2.py`            -> Gate 6a, Ausgang bleibt aus
3. `uv run python smoke_ppk2.py --power-on` -> Gate 6b, 3,3 V an
4. `uv run python flash.py firmware/build/rig_selftest.elf` -> Gate 6c
5. `uv run python uart_collect.py`          -> Gate 6d
6. `uv run python smoke_ppk2.py --power-on --logic --seconds 3` -> Gate 6e

Der Pico muss beim Flashen vom PPK2 versorgt sein -- ohne 3,3 V antwortet
der RP2350 nicht auf SWD.
