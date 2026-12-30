# Wiring of the energy measurement rig

Sources (looked up, not guessed):

* Raspberry Pi 3-pin Debug Connector Specification, RP-003139-SP-4
* Raspberry Pi Debug Probe Documentation (wire colours on the U connector)
* Raspberry Pi Pico 2 Datasheet RP-008299-DS, Figure 2 (pinout) / section
  "Mechanical specification"

```
PC --USB-- Debug Probe --SWD(JST-SH "D")--\
                        --UART("U")-------> Pico   <--3V3 Pin36-- PPK2 --USB-- PC
                                                  \--GP2..GP9---> PPK2 Logic D0..D7
                        Pico USB socket stays EMPTY
```

§0-§7 are the Pico rigs; §8 is STM32, prepared from documents and untested.

## 0. Initial state

* PPK2 output off (default after plugging in; the scripts additionally
  enforce it at startup).
* The Pico's USB socket is empty and stays empty. Otherwise VBUS feeds back through the onboard
  SMPS and the current measurement is worthless.
* Brand-new PPK2: update the firmware first. A factory PPK2 reports itself
  with bcdDevice 1.00 and only one CDC interface and restarts on EVERY
  close of its serial port (1 s off the bus) -- rigd opens and
  closes the port on every health check, so every job fails. Remedy:
  nRF Connect for Desktop -> Power Profiler -> select the device, accept the offered
  firmware update, close the app (otherwise it keeps the port open).
  Afterwards bcdDevice 3.05, two CDC interfaces (/dev/rig/ppk2-<serial>-meas and
  -aux) and no more reset on close. Observed 2026-09-15 on
  D1B1D4A83E57. The USB cable belongs in the "USB DATA/POWER" socket;
  "USB POWER ONLY" never enumerates.

## 1. SWD -- probe "D" to Pico 2 "DEBUG"

The 3-pin JST-SH cable from the probe box, plugged in at both ends. The
connector is keyed, there is only one orientation -- nothing to
decide here. This applies to Pico 2, Pico 2 W, Pico H and Pico WH. A Pico
without H and a Pico W have three solder pads instead of the connector (DEBUG: SWCLK /
GND / SWDIO); solder in a pin header there and plug in the single-wire cable from the
probe box according to the table below -- no keying, so read the
silkscreen.

Pinout according to the spec (only for checking, in case single wires are used):

| Pin | UART signal | Serial debug signal   |
|-----|-------------|-----------------------|
| 1   | RX          | SC  (SWCLK)           |
| 2   | GND         | GND                   |
| 3   | TX          | SD  (SWDIO, bidir.)   |

The Pico 2 DEBUG connector sits at the bottom edge of the board (silkscreen on
the back: SWDIO / GND / SWCLK).

## 2. UART -- probe "U" to Pico 2 GP0/GP1

Wire colours on the U connector according to the official probe documentation:

| Colour  | Signal at the probe          | goes to          |
|---------|------------------------------|------------------|
| Orange  | TX/SC  (probe output)        | GP1 = Pin 2 (UART0 RX) |
| Black   | GND                          | GND = Pin 3      |
| Yellow  | RX/SD  (probe input)         | GP0 = Pin 1 (UART0 TX) |

Mnemonic from the documentation: "Debug Probe RX connected to Pico TX pin" and
"Debug Probe TX connected to Pico RX pin" -- i.e. crossed.

The firmware uses uart0 on GP0/GP1 at 115200 8N1.

## 3. Supply -- PPK2 source meter to 3V3

| PPK2                | Pico 2                   |
|---------------------|--------------------------|
| VOUT (Source Meter) | Pin 36 = 3V3(OUT)        |
| GND                 | Pin 38 = GND             |

This bypasses the onboard SMPS and measures only MCU + flash (on the W boards
additionally the idle CYW43).

Two remarks on this:

* The onboard SMPS is off by itself in this configuration: 3V3_EN
  (Pin 37) is tied to VSYS via 100 kOhm, and VSYS is unpowered without USB.
  To be completely sure, additionally bridge Pin 37 (3V3_EN) to GND --
  a jumper that hard-disables the regulator. Recommended, but not mandatory.
* The datasheet describes Pin 36 as an output. Back-feeding is the
  commonly used method for low-power measurements on Pico boards, but
  not officially documented. Therefore: wire first, then apply voltage --
  never the other way round.

## 4. Signals -- GP2..GP9 to PPK2 logic port D0..D7

| Pico          | PPK2 Logic Port | Signal                          |
|---------------|-----------------|---------------------------------|
| Pin 4  = GP2  | D0              | signal 0                        |
| Pin 5  = GP3  | D1              | signal 1                        |
| Pin 6  = GP4  | D2              | signal 2                        |
| Pin 7  = GP5  | D3              | signal 3                        |
| Pin 8  = GND  | --              | Ground, NOT D4 -- do not count it |
| Pin 9  = GP6  | D4              | signal 4                        |
| Pin 10 = GP7  | D5              | signal 5                        |
| Pin 11 = GP8  | D6              | signal 6                        |
| Pin 12 = GP9  | D7              | signal 7                        |
| Pin 3  = GND  | GND             |                                 |
| Pin 36 = 3V3  | VCC             |                                 |

`signal n` is on GPIO `pin_d0 + n` (`rig_marker` default `pin_d0 = 2`)
and on PPK2 input Dn; the host assigns the names, the firmware only
determines which signals it drives and what they mean (`INTERFACE.md` §1).
The registry holds the mapping per rig in `logic_map` (`d0 = "GP2"` ...).

Since 2026-09-15 all four rigs are wired this way (registry `wiring = 1`).
Acceptance: `rigctl selftest <rig> --runs 5` checks all eight signals: they
rise with a common edge, `signal n` falls after (n+1) ms --
every wire has its own pulse width, so a swapped or dead wire
is noticed.

The pin order on the logic port is printed in the silkscreen right next to the
connector on the PPK2 -- read it before plugging in.

**The VCC bridge is mandatory**, not optional. Measured on 2026-09-01:
without it D0 reads a constant 1, even when the DUT is completely
unpowered and GP2 is guaranteed to be at 0 V. The VCC pin sets the
level reference of the input stage; without it the channel does not follow the pin.
With the bridge: 50.3 % high share at 10 Hz, as output by the firmware
(selftest firmware of that time).

VCC of the logic port and VOUT of the source meter are both on Pin 36 --
that is not a conflict but the same electrical node. VCC is a
reference input, not a second supply output. The node can be tapped
at Pin 36, at the VOUT terminal of the PPK2 or in the middle of the wire.
NOT suitable: Pin 35 (ADC_VREF) -- it is connected to the same rail via 201 Ohm,
so as soon as current flows the reference is no longer correct.

## 5. Common ground

Probe, Pico and PPK2 must see the same ground. This is satisfied via:

* Pin 2 of the D connector (SWD ground, probe <-> Pico)
* the black wire of the U connector (UART ground, probe <-> Pico)
* PPK2 GND to Pico Pin 38
* PPK2 logic GND to Pico Pin 3

Both USB grounds (probe and PPK2) are connected to the same PC anyway.

## 6. Pico W / Pico 2 W

The CYW43 is on the same 3V3 rail but stays unpowered: WL_REG_ON
(GP23) is never driven, the pad pull-down holds it in power-down. The
onboard LED is attached to the CYW43 -- W boards do NOT blink at boot; the sign of life
is the `boot` line on the UART. GP25 is WL_CS on the W boards; the
shared selftest firmware (PICO_BOARD=pico or pico2) briefly switches it as an "LED" at
startup -- electrically harmless, CS high with REG_ON low is the
chip's normal idle state. GP2..GP9 are free on all four boards.

## 7. Power-on order

1. Wire everything, PPK2 output off. `<ppk2>` and `<probe>` are the
   rig's serial numbers from `/srv/rig/registry/rigs.toml`; as soon as more than
   one device is on the bus, `--ppk2-serial`/`--probe-serial` are required.
2. `uv run python smoke_ppk2.py --ppk2-serial <ppk2>`            -> Gate 6a, output stays off
3. `uv run python smoke_ppk2.py --ppk2-serial <ppk2> --power-on` -> Gate 6b, 3.3 V on
4. `uv run python flash.py --probe-serial <probe> --ppk2-serial <ppk2> --power firmware/build-<dut>/rig_selftest.elf` -> Gate 6c (build per DUT, README "Building firmware")
5. `uv run python uart_collect.py --probe-serial <probe> --ppk2-serial <ppk2> --power` -> Gate 6d
6. `uv run python smoke_ppk2.py --ppk2-serial <ppk2> --power-on --logic --seconds 3` -> Gate 6e
7. `rigctl selftest <rig> --runs 5` -> acceptance of all eight signals (signal 0..7 to D0..D7)
   and of the accuracy of the UART cut

The Pico must be powered by the PPK2 during flashing -- without 3.3 V
the DUT does not respond on SWD.

## 8. STM32 (prepared, not commissioned)

Prepared from documents, not yet wired or measured; check against your board's
user manual before wiring.

The board model is not decided. First the checklist that holds for every board,
then one table per Nucleo family. No STM32 rig is wired, and rigd has no ST-Link
health check, VCP UART lookup or STM32 firmware backend yet.

Short names for the sources: UM1724 Rev 17 (Nucleo-64), UM1974 Rev 11
(Nucleo-144), UM1472 Rev 9 (STM32F4 Discovery); "MB1136" = schematic MB1136 rev
C-04 (st.com); "MB1137" = schematic MB1137 rev B-01 (an ST PDF taken from a
university mirror, no st.com URL found); RM0368 (F401 reference manual).

### Board-independent checklist

* [ ] **PPK2 on the MCU's own VDD node**, behind the opened IDD jumper, at 3.3 V
  (Source Meter). Never on the regulator side: the board regulator stays on
  while the board USB is plugged in (selector at its default U5V), and the
  opened jumper is what keeps it apart from the PPK2 (UM1724 §7.5.3 and Table 9;
  UM1974 §7.4.2 and Table 7; MB1136 sheets 2 and 4; MB1137 sheet 1). ST neither
  recommends nor forbids this setup; what it documents is an ammeter in the
  jumper (same sections).
* [ ] **Logic port VCC on the same VDD node as VOUT**, logic GND to the board's
  GND. Not +3V3, IOREF or AVDD (Nordic PPK2 user guide, "Logic port" and
  "Connectors"; quoted through a summariser, may not be verbatim).
* [ ] **SWD**, one of two variants:
  * on-board ST-Link: both selector jumpers ON, nothing to wire (UM1724 §7.3;
    UM1974 §7.2). Set `openocd_interface = "interface/stlink.cfg"`. That config
    needs ST-Link firmware J24 or newer on a V2/V2-1; every V3 qualifies
    (openocd acff23f, `src/jtag/drivers/stlink_usb.c`).
  * Raspberry Pi Debug Probe (`interface/cmsis-dap.cfg`): both jumpers OFF,
    "D" cable on the target-side pins of the selector header: orange (SC) to
    pin 2, yellow (SD) to pin 4, black to any GND (MB1136 sheet 4, MB1137;
    Raspberry Pi Debug Probe documentation). The probe has no reset line
    (same documentation); openocd resets the STM32 by software without any
    extra `reset_config` (openocd acff23f, `tcl/target/stm32f4x.cfg`,
    `stm32f7x.cfg`, `src/target/cortex_m.c`).
* [ ] **Never an external probe on the ST-Link's output connector** (CN4 on
  Nucleo-64, CN6 on Nucleo-144): it reaches the ST-Link, not the MCU (UM1724
  Table 4 and §7.4.4-7.4.5; UM1974 Tables 4 and 5).
* [ ] **UART 115200 8N1**, through the ST-Link virtual COM port or the probe's
  "U" cable (pins per family below).
* [ ] **D0..D3 on four consecutive free pins of one GPIO port** (one BSRR write
  switches them together). The pins below are a choice, not a requirement.
* [ ] **Common ground**: probe or ST-Link, board and PPK2, as in §5.
* [ ] **Board USB always plugged into the rig host**, also with the Debug Probe.
  It powers the ST-Link; a powered DUT would otherwise feed the unpowered
  ST-Link through its non-5V-tolerant pins and that current would be measured
  (STM32F103x8/xB datasheet DS5319 Rev 20; MB1136 sheet 4; UM1724 Table 10).

### Power-on order

ST documents none for this setup; this is derived from the back-power rules above
and the Debug Probe documentation. The first time, the two checks under
Acceptance go between the steps.

1. Wire everything with the PPK2 output off, GND before the signals.
   The first time: the continuity check, still unpowered.
2. Plug in the board USB and wait until the ST-Link has enumerated (COM LED).
   The first time: the VDD check, before step 3.
3. Switch the PPK2 output on.
4. Before unplugging the board USB, switch the PPK2 output off.

### Acceptance

Both checks come before the PPK2 output is first switched on.

* [ ] After step 1, unpowered (board USB unplugged, PPK2 output off).
  Continuity: the VDD point you feed (CN7-5 on Nucleo-64, CN11-5 on
  Nucleo-144) connects to the removed jumper's MCU-side pin.
* [ ] After step 2, board USB plugged in, PPK2 output off: VDD measures about
  0 V (STM32 datasheets, FT pins; PH0 is the uncertain case, see MCO below).
  Measure it yourself: the ST-Link's "target voltage" is read on the regulator
  side and says nothing about the DUT (MB1136 sheet 4; MB1137 sheet 3). If VDD
  is not about 0 V, stop: something back-powers the MCU. Find it before you
  switch the PPK2 on or measure.

`rigctl selftest` is not part of it: there is no STM32 selftest firmware, and the
selftest checks eight signals, not four.

### Measurement hygiene

* **LEDs on MCU pins** count as DUT current when driven. Nucleo-64: LD2 on PA5
  (UM1724 Table 10). Nucleo-144: the user LEDs on PB7 and PB14; LD1 on PB0 is
  buffered by U7, so PB0 sees only about 16 uA (UM1974 §7.5 and Table 19;
  MB1137). Keep them low. The Nucleo-64 power LED is not on VDD (UM1724
  Table 10; MB1136).
* **Nucleo-64 user button:** PC13 has a 4.7 kOhm pull-up to VDD (R30); do not
  drive it low (MB1136 sheet 3).
* **8 MHz MCO into PH0:** the ST-Link drives the MCU's OSC_IN by default
  (MB1136 revision C-02 and later, check the sticker; MB1137). Put PH0/PH1 in
  analog mode when HSE is unused, use HSE bypass on purpose, or open SB16/SB50
  (Nucleo-64) or SB112/SB149 (Nucleo-144) (UM1724 §7.9.1; UM1974 §7.8.1;
  datasheet DS10086).
* **Ethernet PHY (Nucleo-144):** its supply is not on VDD, but its 50 MHz REF_CLK
  drives PA1 and corrupts the MCU current. Power the PHY down (register 0 bit 11)
  or remove SB13 (UM1974 §7.7 and §7.11 note 3). The same net has a 10 kOhm
  pull-up (R47) to +3V3_PER, reaching PA1 through SB13 (MB1137 sheet 5).
* **DBGMCU:** openocd's stock STM32 configs set DBGMCU_CR so that the clocks keep
  running in Sleep/Stop/Standby, and only a power-on reset clears it (openocd
  acff23f; RM0368 §23.16). The rig's STM32 recipe replaces that handler and
  clears the bits (`rig/targets.py`). Any other debug session with the stock
  config leaves them set until the next PPK2 off/on.
* **Debug domain:** openocd does not release its debug power-up request on exit,
  so it stays until a power-on reset; the current cost is not measured (openocd
  acff23f, `src/target/adi_v5_swd.c`). `start = "boot"` in the job power-cycles
  between flashing and the measured span; `start = "uart"` does not.
* **Proving the power cycle:** a boot banner that prints RCC_CSR and then sets
  RMVF shows PORRSTF = 1 in the measured run only if the PPK2 was switched off
  and on between flashing and measurement (RM0368 §6.3.18 p.131-132).

### Nucleo-64, MB1136 (checked for F401RE / F411RE / F446RE)

The IDD jumper, headers and ST-Link wiring hold for the whole family. The free
pins were checked only for these three models; for any other, re-check them in
the board's user manual.

| Item | Wiring | Source |
|------|--------|--------|
| IDD jumper | **JP6 removed** (nothing in its place: MCU unpowered) | UM1724 §7.8 p.24 |
| PPK2 VOUT and logic VCC | **CN7-5 (VDD)**. To use the JP6 pin instead, find by continuity which one connects to CN7-5 | MB1136 sheets 2 and 5; UM1724 Table 29 |
| PPK2 GND | CN7-19 or CN7-20 | UM1724 §7.3 and Table 29 |
| Never for VOUT or VCC | +3.3V (CN6-4, CN7-16), IOREF (CN6-2, CN7-12), AVDD/AREF (CN10-7, CN5-8) | MB1136 sheets 2, 3 and 5; UM1724 Table 29 |
| Power selector | JP5 on pins 1-2 (U5V, default) | UM1724 §7.5.1 and Table 8 |
| D0..D3 | PC6 = CN10-4, PC7 = CN10-19, PC8 = CN10-2, PC9 = CN10-1 | UM1724 Table 29; MB1136 sheet 3 |
| Logic GND | CN10-9 or CN10-20 | UM1724 Table 29 |
| SWD, ST-Link | both CN2 jumpers ON (NRST via SB12) | UM1724 §7.3 |
| SWD, Debug Probe | both CN2 jumpers OFF; orange CN2-2, yellow CN2-4. Or CN7-15 (SWCLK, PA14) and CN7-13 (SWDIO, PA13) | MB1136 sheet 4; UM1724 §7.3 and Table 29 |
| UART, ST-Link VCP | USART2, PA2 TX / PA3 RX (SB13/SB14 ON, default); on no header | UM1724 §7.10 p.26 and Table 10 |
| UART, Debug Probe, listen only | yellow to the CN3 "RX" pin (= PA2), black to GND, orange unconnected | MB1136 sheets 3 and 4; UM1724 Table 10 |
| UART, Debug Probe, both directions | firmware on USART1: yellow to CN10-21 (PA9 TX), orange to CN10-33 (PA10 RX) | UM1724 Table 29; datasheets DS10086, DS10693 |

### Nucleo-144, MB1137 (checked for F746ZG / F767ZI)

The IDD jumper, headers and ST-Link wiring hold for the whole family. The free
pins and the Ethernet PHY were checked only for these two models; for any other,
re-check them in the board's user manual.

**The morpho headers CN11 and CN12 are not populated** (bare holes, UM1974
§7.15 p.69). Every CN11/CN12 entry below needs a soldered header or wire; the
Zio connectors CN8, CN9 and CN10 are the solder-free route.

| Item | Wiring | Source |
|------|--------|--------|
| IDD jumper | **JP5 removed** (and see the PHY under "hygiene") | UM1974 §7.7 p.25 |
| PPK2 VOUT and logic VCC | **CN11-5 (VDD)**, or solder-free the MCU-side pin of JP5: find it by continuity to the CN11-5 hole. No Zio CN8 pin is VDD | MB1137 sheets 1 and 6; UM1974 Tables 19 and 21 |
| PPK2 GND and logic GND | CN9-12; with soldered headers also CN11-19, -20 or -49 | UM1974 Tables 19 and 21 |
| Never for VOUT or VCC | the +3.3V rail, IOREF, AVDD, AREF | UM1974 Tables 12 and 19; MB1137; Nordic PPK2 user guide |
| Power selector | JP3 on pins 3-4 (U5V, default) | UM1974 §7.4.1 |
| D0..D3 | PD4 = CN9-8, PD5 = CN9-6, PD6 = CN9-4, PD7 = CN9-2 (the same signals as CN11-39, -41, -43, -45) | UM1974 Tables 19 and 21 |
| SWD, ST-Link | both CN4 jumpers ON (NRST via SB111) | UM1974 §7.2 |
| SWD, Debug Probe | both CN4 jumpers OFF; orange CN4-2, yellow CN4-4. Or CN11-15 (SWCLK), CN11-13 (SWDIO) | MB1137; UM1974 §7.2 and Table 21 |
| UART, ST-Link VCP | USART3, PD8 TX / PD9 RX (SB5/SB6 ON, default) | UM1974 §7.9 p.27 |
| UART, Debug Probe, listen only | yellow to CN12-10 (PD8), orange unconnected (the ST-Link already drives PD9) | UM1974 §7.9 and Table 21 |
| UART, Debug Probe, both directions | firmware on USART6: yellow to CN10-14 (PG14 TX), orange to CN10-16 (PG9 RX). Not USART2: PD5/PD6 collide with D0..D3 | UM1974 Table 19 |

The STM32F4 Discovery is left out: its "3V" rail for the on-board peripherals
(about 3.3 V minus a diode drop, MB997 D-01 sheet 2) does not match the 3.3 V the
rig's energy maths assumes (`VDD_V` in `rig/signals.py`), and its ST-Link VCP is
not wired to the MCU (UM1472 §7.3.3 p.18).
