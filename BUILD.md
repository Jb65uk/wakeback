# Build one puck on a breadboard

Goal: one working puck on the bench, then a first real track off the water, before any PCB or case.
Build it in stages and check each one before adding the next. If something doesn't work, you'll know which part it is.

**Two ways to build it:** on a breadboard (below), or on the **carrier board**: a 60 mm round PCB the same modules solder onto, about £5 for five from JLCPCB. See `hardware/carrier/README.md`. The stages and checks below are the same either way.

## Shopping list

Prices checked 26 Sept 2026, including VAT. Stock moves, so check before ordering.

| Part | Where | Price | Notes |
|---|---|---|---|
| Seeed XIAO ESP32S3, **pre-soldered headers** | [The Pi Hut](https://thepihut.com/products/seeed-studio-xiao-esp32s3) | £8.20 | For the breadboard. The PCB later uses the Plus (16 MB); this one has 8 MB, plenty for testing |
| Adafruit BNO085 9-DOF IMU (heel/pitch) | [SB Components](https://shop.sb-components.co.uk/products/adafruit-9-dof-orientation-imu-fusion-breakout-bno085-bno080-stemma-qt-qwiic) (in stock) or [The Pi Hut](https://thepihut.com/products/adafruit-9-dof-orientation-imu-fusion-breakout-bno085-bno080-stemma-qt-qwiic) (sold out today) | £27 | Comes with header pins to solder on |
| Beitian **BE-880** GPS (u-blox M10) | Amazon UK / AliExpress, search "BE-880 GPS M10" | about £15–20 | Make sure it says **BE-880** or M10. The older **BN-880** (M8) works but isn't as good. Ignore its compass wires |
| LiPo 1200 mAh, JST-PH, with protection | [The Pi Hut](https://thepihut.com/products/1200mah-3-7v-lipo-battery) | £8 | 62 × 35 × 5 mm. Any 1000–1200 mAh single-cell with protection will do |
| TP4056 charger boards **with protection** (DW01), USB-C, pack of 5+ | Amazon UK, search "TP4056 USB-C protection" | about £6 | The ones with 6 pads: IN+ IN− B+ B− OUT+ OUT− |
| Qi receiver, 5 V 1 A, with coil | [Amazon UK (VBESTLIFE)](https://www.amazon.co.uk/Vbestlife-Wireless-Charging-Receiver-Standard-default/dp/B08H8LL341) | about £5–8 | Any "Qi receiver module 5V 1A" |
| Qi charging pad | any phone pad | about £10 | Or one you already have |
| Breadboard, jumper wires, 4 × 100 kΩ, 1 × 330 Ω, 1 LED | any starter kit | about £10 | Skip what you already have |
| JST-PH 2-pin sockets / pigtails | Amazon UK | about £5 | So the battery plugs in rather than being soldered |
| **12 mm waterproof push button**, momentary, anti-vandal, IP67, flat head, with a 3 V ring LED (Daier GQ12H2-10EM-S or any "12mm metal momentary push button ring LED 3V") | Amazon UK / AliExpress / eBay | about £2–4 | The on/off button in the side of the case. 4 solder pins: two for the switch, two for the LED. The 2-pin version without the LED works too. Add a 100 Ω resistor for the ring LED |

For the **carrier board** instead of a breadboard, add: a JST-PH 2-pin through-hole socket (B2B-PH-K-S), and two 7-pin 2.54 mm female headers for the XIAO. The resistors and LED can be fitted by JLCPCB when you order (about £8–10 extra); to solder them yourself, add 100 kΩ ×4 and 300–330 Ω ×1 in **1206** size and an **0805** LED.

About **£85–95** with the pad and breadboard, **about £70** for the puck parts alone.

Tools: soldering iron (IMU headers, two wires on the XIAO's battery pads, TP4056 wires), multimeter (to check battery polarity).

### Before you start: LiPo safety
- **Check the battery polarity with a multimeter before plugging it in anywhere.** Cheap LiPos swap red and black on the JST plug more often than you'd think. Reversed = dead charger, possibly a hot battery.
- Never short the battery leads, and never leave a LiPo charging unattended on a bench.
- For now, don't leave it on the Qi pad **and** plugged into USB at the same time (two chargers on one cell). A minute for testing is fine.
- The TP4056 boards charge at 1 A out of the box. That's quicker than this battery likes (it recommends about 0.6 A). For bench tests it's OK; before real use, swap the small resistor marked R3 (or R-prog) for **2.2 kΩ** (about 550 mA).

## Software

1. Install the **PlatformIO** extension in VS Code.
2. Open the folder `firmware/puck` (just that folder) in VS Code. This is the real firmware; it's what you flash at every stage.
3. Plug the XIAO in with a USB-C data cable. Click **Upload** (→ on the blue bar). First time takes a few minutes while it downloads the tools.
4. Click the **Serial Monitor** (plug icon). Type `h` and Enter for the commands.

Every 5 seconds it prints a status line like (`q` pauses it):

```
GPS 3D 14 sats 10 Hz +/-1.8 m | 3.21 kn 045 | heel +12.3 pitch  -1.0 twist 0 deck mag 2 | batt 3.98 V 78% off pad | ble advertising | 0 track(s), 4.4 MB free
```

There is no WiFi in the puck and no setup page: everything else is done from the WakeBack app over Bluetooth.
With the puck awake, **You → Pucks → Set up a puck** in the app finds it; after that, tapping the puck there shows
the live readings, level calibration and settings (see `firmware/puck/README.md`).

## Stage 1: the XIAO on its own

Push the XIAO into the breadboard across the middle gap, USB end at the edge. Upload the firmware.

**Check:** the start-up report (type `i`) says `GPS: NOT FOUND` and `IMU: NOT FOUND` (nothing's connected yet) and the LED blinks slowly. Storage says ok with about 4.4 MB free.

## Stage 2: GPS

| BE-880 wire | goes to XIAO |
|---|---|
| VCC (red) | 3V3 |
| GND (black) | GND |
| TX (from the GPS) | **D7** |
| RX (to the GPS) | **D6** |
| SDA / SCL (compass) | leave unconnected |

Wire colours vary between sellers: go by the labels on the board. TX goes to the XIAO's receive pin (D7), and RX to D6. Crossed is correct.

Press the XIAO's reset button (or re-open the monitor). Put the GPS on a window sill or outside, antenna (the square ceramic side) facing the sky.

**Check:** `GPS: found at 38400 baud, 10 Hz, sea mode`. Within a minute or two outside: `3D fix`, 10+ sats, `10 Hz`, accuracy under 3 m. Indoors it may never get a fix; that's normal.

If it says NOT FOUND: swap D6/D7, check 3V3 and GND.

## Stage 3: heel and pitch (BNO085)

Solder the header pins onto the BNO085 first.

| BNO085 pin | goes to XIAO |
|---|---|
| VIN | 3V3 |
| GND | GND |
| SDA | **D4** |
| SCL | **D5** |

Reset. **Check:** `IMU: found`. Put the breadboard flat, open the puck in the WakeBack app (You → Pucks, tap it) and tap **Boat is level**. Heel and pitch read about 0.

Now decide which way the puck will sit on the boat, and tip the board the way the boat heels **to starboard**: heel should go **positive**.
- If heel goes negative: **Advanced → Heel reads backwards** on the puck's screen in the app.
- Which way up it sits (on deck or under the thwart) and the twist from the bow are learnt by themselves once it's on the boat.

These settings are remembered.

## Stage 4: status LED

D3 → 330 Ω → LED long leg; LED short leg → GND.

**Check:** slow blink with no GPS fix, one blink a second with a fix, double blink when recording.

## Stage 4b: the push button

D2 → one switch pin; the other switch pin → GND. If it has a ring LED: D9 → 100 Ω → LED+ (the pin marked + or with the longer lead); LED− → GND. The two switch pins are the ones marked NO (or C and NO); don't use NC if it has one.

**Check:** tap it: recording starts (double blink), tap again: stops. Hold it 2 s: three quick blinks and the monitor says `Sleeping`, then the USB serial port vanishes (the XIAO is in deep sleep). Press it: it wakes and the monitor comes back. A very short knock on the button doesn't wake it. The ring LED copies the status LED; on the Qi pad it breathes while charging and goes solid when full.

Left still for 30 minutes (off the pad, not recording) it sleeps by itself; turn *Switch itself off* off on the puck's screen in the app for bench work. While it's asleep the GPS is in backup mode and the IMU idle, but on this board nothing is actually powered down, so it draws a few milliamps asleep: a flat battery after a few days off the pad rather than weeks. Fine for a puck that lives on its pad.

**Flashing a sleeping puck:** the USB port isn't there while it sleeps. Press the button first, then upload.

## Stage 5: battery and charger

**Unplug the USB first.**

1. **Check the battery polarity** with the multimeter.
2. Battery → TP4056 **B+ / B−**.
3. TP4056 **OUT+ / OUT−** → the XIAO's **BAT+ / BAT−** pads underneath (solder two short wires). Nothing goes to the XIAO's 5V pin.
4. Battery sense: TP4056 OUT+ → 100 kΩ → **A0** (D0) → 100 kΩ → GND.

Unplug USB: the XIAO should run from the battery (LED blinking). Plug USB back in to see the monitor.

**Check:** `batt 3.9x V nn%`. The reading should be within about 0.05 V of the multimeter across the battery.

## Stage 6: wireless charging

1. Qi receiver 5 V out → TP4056 **IN+ / IN−** (the pads beside its USB socket).
2. Pad sense: Qi 5 V → 100 kΩ → **A1** (D1) → 100 kΩ → GND.
3. Lay the Qi coil flat on the pad.

**Check:** the TP4056 red LED lights (charging), the monitor says `on the pad, charging`. Lift the coil: `off the pad`. When full the TP4056 LED goes blue/green and the monitor says `full`.

If the pad doesn't start: centre the coil, and try another pad. Some are fussy with small coils.

## Stage 7: first real track

1. Tap the button (or type `r`) to start recording.
2. Unplug USB, put the breadboard in a food box, and go for a walk, a bike ride, or better, a sail. It records whenever it has a fix, and stops by itself after 10 minutes still (or tap again).
3. Back home: open WakeBack next to the puck (press its button if it's gone to sleep). **You → Pucks**, tap the puck, **Get its tracks**: the track comes over Bluetooth and lands on the Sails tab; tap it to replay. With the app left open it does this by itself within a minute or two.

About 18 hours of sailing fits in the 4.4 MB track store (5 points a second while moving, about 12 bytes a point in the puck's compact format; the app turns it into plain CSV).

## Stage 8: on the boat

It's been running the real firmware all along. Once the carrier board is in its case, set it up from the WakeBack app (**You → Pucks → Set up a puck**, with the puck awake and the phone next to it): the puck number, and a key from your account that makes the puck yours. There is no WiFi name or password to give it. From then on it records by itself when the boat moves off, and its tracks come over Bluetooth to your phone whenever WakeBack is open nearby. See `firmware/puck/README.md`.

## What's not on the breadboard (yet)

- The AO3401 GPS power switch (only matters for sleeping for weeks; the button sleep above is "a few mA").
