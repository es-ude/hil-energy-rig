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
