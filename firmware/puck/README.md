# Puck firmware

The firmware for a puck, on the breadboard (BUILD.md) or the carrier board in its case. There is no WiFi in the puck:
everything goes over Bluetooth LE to the WakeBack app on the owner's phone (`src/ble.h` has the protocol).

What it does on its own:

- **Records when the boat moves off.** It remembers where it sat still for 20 s (trolley, pontoon, start line); once it's 30 m away and has held more than 0.5 kn for 5 s it starts a track, including the minute before, so the start isn't lost. The held speed is what keeps indoor GPS wander (which drifts 30 m but never holds a speed) from starting a track on the bench. Switched on while already launching, with no rest point to move off from, it starts once the boat is clearly under way instead: a clean fix (5 m or better), over 1 kn held for half a minute and 50 m covered. After 10 minutes (a setting) without moving 20 m the sail is over and the file closes; time without a usable GPS fix counts as not moving, so a short dropout costs nothing but a track started by a knock in the kit bag ends too. A tap of the button starts or stops a track by hand instead; a track started by hand ends the same way. Pulling an old track over Bluetooth doesn't interrupt one being recorded.
- **Knows a car from a boat.** More than 30 knots (35 mph) held for 20 seconds means it's on the road: it won't start a track, bins one that began with the drive (a sail still open when the car pulled away is closed and kept), and the drive doesn't keep it awake. Normal again after 5 minutes without road speed. A track started with the button is left alone.
- **5 Hz while moving (1, 2, 5 or 10 from the app), 1 Hz while still.** Points are stored in a compact binary form (`src/track.h`: a full record every 65 points, small deltas between, about 13 bytes a point) so about **18 hours** of actual sailing fits in the 4.5 MB track store at 5 Hz (9 h at 10, 45 h at 2). The app pulls the raw `.wbt` files over Bluetooth and decodes them itself (`app/lib/puck/wbt.dart`). A short track (under 10 points) is binned.
- **Belongs to one person.** When it's set up, the app gives it a key the server issued to the owner's account. From then on an app has to prove it holds that key (HMAC of a fresh nonce, the key never goes over the air) before the puck will say anything beyond "hello". Hold the button 6 s to open a 10-minute pairing window for a new owner; giving it a different key erases the tracks on it. The advert carries two bytes of a hash of the key, so the app only lists your own pucks.
- **Calibrates itself**: which way up it's mounted (on deck or under the thwart) from gravity while it sits still for half a minute (once learnt it takes ten minutes the other way up, off the pad and not recording, to change it, so a capsize doesn't; told from the app, it stays as told); the twist from the bow from the compass against the GPS course while you sail straight (saved once it agrees for a minute); level is one button in the app with the boat sat level, and is kept in the puck's own frame so it's still right after the twist has been learnt. Heel is + to starboard, pitch is + bow up.
- **Rests when it's left alone.** Off the pad, not recording, and nothing has tilted or gone anywhere for 3 minutes: the GPS goes to standby and the IMU drops to its bare accelerometer (Bluetooth stays up, the LED gives one short blink every 4 s). A 3° tilt or a knock — someone stepping aboard, the trolley moving — wakes it and the GPS is back with a hot start in a second or two; where it was resting is remembered, so sailing off from there still starts a track. It never rests while a track is being recorded, nor before the GPS has had its first fix. On the pad it rests the same way after a minute, until it's lifted. That, the CPU at 80 MHz and the GPS running only as fast as the track is logged are what stretch the 1200 mAh cell.
- **Sleeps** after 30 minutes (a setting, or off) without the boat under way, off the pad (hold the button 2 s to sleep now); a press, or being put on the pad, wakes it. GPS goes to backup mode so it gets a fix quickly on waking. Sent to sleep while it's on the pad it stays asleep until the button. On the pad the GPS rests after a minute so the pad's few hundred mA go into the battery.
- **Firmware updates** from the app over Bluetooth. A new image runs on probation until a phone gets through to it over Bluetooth. If it crashes first, or a phone connects but can't get through before the puck next sleeps, the old firmware comes back. If no phone tries at all, it is kept when the puck goes to sleep (having run at least two minutes with Bluetooth advertising and a sensor alive): nobody being about is no reason to undo an update. An update cut off part-way is thrown away and can simply be sent again.
- **Looks after itself.** If the main loop ever stops for 30 s (a hung sensor call) a watchdog restarts the puck rather than leave it awake doing nothing, and a boat under way is picked up again as above. A GPS or IMU that doesn't answer at start-up is tried again every 15 s.

## Flashing it the first time

Either open this folder in VS Code with PlatformIO and **Upload** over USB (a build from your PC calls itself `dev-<commit>`; releases are `1.0.N`), or take `puck-full.bin` from the latest `puck-N` release on GitHub and write it at address `0x0` with any ESP32 flasher (for example https://espressif.github.io/esptool-js/ in Chrome: connect, address `0x0`, Program). Later updates come from the app.

## The button and the LED

This table is the one place these are written down.

| Press | Does |
|---|---|
| tap | start / stop recording by hand |
| hold 2 s, let go after three blinks | sleep |
| keep holding to 6 s, five quick blinks | pairing window open for 10 minutes (or closed again) |
| press when asleep | wake (a knock shorter than 0.3 s doesn't). The press that wakes it doesn't count as a tap |

| LED | Means |
|---|---|
| slow blink | no GPS fix yet |
| one blink a second | fix, waiting for the boat to move |
| one short blink every 4 s | resting (left alone): wakes when the boat moves |
| double blink | recording |
| fast blink | pairing window open (or the puck has no key yet) |
| steady on | sending a track or taking a firmware update |
| five quick blinks then a pause | flash full, nothing being recorded |

On the pad the ring LED breathes while charging and is solid when full.

## Bluetooth

Always on while the puck is awake, advertising as `WakeBack puck N`. The app (You → Pucks) finds it, authenticates, and from its page shows live numbers, sets level / mounted on deck / under the thwart, starts and stops recording, pulls the tracks (and tells the puck to delete each one once it has it), and pushes firmware. Commands, replies and the data stream are in `src/ble.h`.

## Serial monitor (115200)

A status line every 5 s, and: `h` help, `s` status now, `q` pause/resume the status line, `i` start-up report (with what to check if the GPS or IMU wasn't found), `r` start/stop recording, `l` list tracks, `erase` (the whole word) erase all tracks, `p` pairing window on/off, `forget` (the whole word) drop the key so any app can set it up, `x` sleep. The status line says `GPS resting` while it rests. Everything else (puck number, level, heel sign, twist) is set from the app.

## Partitions

Two 1.7 MB app slots (so an update can roll back) and 4.5 MB for tracks on the 8 MB XIAO. The 16 MB XIAO Plus for the v2 board gets a bigger table later.
