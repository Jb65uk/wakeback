# WakeBack roadmap: sailing's version of a running app

Everyone records their own sailing, looks back at it, and shares it with friends or an event.
The club base station (dock + projector) is one more way of recording, for training days with lots of people.

> **Since 26 Oct 2026: Bluetooth only.** A puck talks only to its owner's phone, over Bluetooth, and the phone syncs
> to the server. There is no club dock, no dock Pi and no WiFi in a puck. The sketch below and the dated entries
> further down are kept as history; where they describe the WiFi dock, they are marked superseded.

```
own puck ─► own phone (the app is a pocket dock) ─┐
                                                   ├─► WakeBack server (app.py, at home behind Cloudflare)
club pucks ─► dock Pi at the club ─────────────────┘        accounts · friends · events · venues
```

(The lower branch is history: since 26 Oct there is no dock Pi and no WiFi in a puck. A puck talks to its owner's
phone over Bluetooth, and the phone syncs to the server. See the 26 Oct section.)

## Decisions (27 Sep 2026)

- **Accounts:** invite-only for now (you add people); can open up later without a rebuild.
- **Sign-in:** email + password (no email service needed); the admin resets passwords from /admin. The app stays signed in.
- **Privacy:** a new sail is visible to **friends** by default; any one can be made private or public.
- **Clean-up:** the QR phone-upload page is gone (mates use the app instead); old Bluetooth design dropped.

## Words

- **Session:** a sailing date + venue (`2026-09-20_southport-sc`). Everything replayed together.
- **Track:** one boat's log in a session. Has an **owner** (whose puck/phone sent it: can edit/delete it)
  and a **sailor** (who was in the boat; pucks get lent, so this is set per session).
- **Venue:** where you sailed. Found from the first position; somewhere new gets "New venue near …" until named.
- **Event** (stage 3): a set of tracks replayed together across owners: "Solo open, West Kirby", "Tuesday training".

## Stages

1. **Venues + owner/sailor** ✅ (this change)
   Sessions by date + venue; venue detection, naming, "wrong venue?" move; owner recorded on every track
   (phone profile, puck's owner, or the club); your old date-only folders are converted automatically;
   the app has a "You" profile; sync keeps venues and owners.
2. **Accounts and sharing** ✅
   Email + password accounts on the server (SQLite), approval or auto-approve, admin dashboard at /admin,
   friends, friends/private per track, only the owner (or admin) edits or deletes, the app signs in and
   keeps demo data separate. Not yet: a public read-only link, email "forgot password".
2b. **Sessions tab, stats and the league** ✅
   The app opens on a native Sessions list (tap to replay, Friends/Private switch per session), with Stats
   (miles, hours, sessions, average, top speed, fastest average, longest sail, favourite venue, miles by
   month, a fun comparison) and a friends' League (miles, hours, top speed, best average; this month / year /
   all time; medals). Numbers come from `server/stats.py` (`/api/stats`, `/api/league`, `stats` in
   `/api/sessions`, cached per session in `stats.json`) and the identical Dart port `app/lib/dock/stats.dart`
   for what's on the phone. Private sails stay off everyone's board, including the admin's.
3. **Events and "who else was there?"**
   Create an event, share a link/code, everyone adds their track; the server spots other WakeBack sailors at
   the same venue and time and offers to ask them; a feed of your and your friends' sailing.
4. **Puck setup from the app** (with the firmware) — firmware side ✅ (24 Oct, `firmware/puck`); app + server TO DO
   > **Done over Bluetooth (26 Oct):** the app sets a puck up over Bluetooth (stage 4 in the app came with 0.18.0), and the
   > server issues the puck keys. The "TO DO" above is out of date.
   > **Superseded 26 Oct (see "Bluetooth only" below):** the WiFi parts of this stage — the puck's own
   > `wakeback-puck-N` WiFi and setup page, the dock/hotspot name and password, uploading over WiFi, `X-Puck-Key` on
   > check-ins and uploads — were never the shipped design and are gone. Set-up is over Bluetooth from the app; the
   > key is proved by HMAC and never sent. The push button, auto-record and sleep notes still stand.
   The puck puts up its own WiFi `wakeback-puck-N` (first power-up, or hold the button 6 s) with a setup page:
   live numbers, calibration, the dock/hotspot WiFi name + password, puck number, auto-record, tracks, firmware
   update. It records by itself on movement-from-rest (no speed threshold), uploads to the dock or the app over
   WiFi and deletes once accepted, sleeps after 30 min still (button or the pad wakes it). Sends
   `X-Puck-Key` if one is set; the server issues keys (`/api/pucks/keys`) and checks them on every check-in
   and upload, for the puck number they were issued to.
   **Push button on mk1** ✅ (21 Oct): the first case has a 12 mm waterproof momentary button (ring LED) in the
   side wall instead of the magnet idea: tap = record on/off, hold 2 s = sleep, press = wake, 30 min still = sleeps
   itself. `hardware/case` (flat boss, hole, shorter lid thread, 2 mm taller overall) and `firmware/puck` (D2 button, D9 ring LED).
   On first power-up (or holding the button) the puck puts up its own WiFi `wakeback-puck-N` for a couple of
   minutes; the app joins it and sends hotspot name + password, the owner, and a **puck key** (random,
   issued by the server, tied to the owner's account — club pucks to the club account). The puck sends the
   key with every upload; nobody types or remembers it. Lost/sold puck → revoke the key in /admin and set it
   up again. Lost hotspot password → change it on the phone and re-tell the puck the same way.
4b. **Firmware: calibrate itself, don't make the sailor do it** — ✅ in `firmware/puck` (which way up from gravity at
   rest; twist from the BNO085 compass vs GPS course while sailing straight; level = one tap on the page; mag
   status, orientation and twist reported in the check-in). Still to do: show it on the app's Dock page.
   > **Superseded 26 Oct:** there is no check-in and no Dock page. The calibration itself stands; it is reported in
   > the puck's Bluetooth `status` and shown on the puck's screen in the app, where "level" is now the one tap.
   - Which way up: gravity at rest → deck cradle or hanging under the thwart; flip heel/pitch signs to suit.
   - Mounting twist: compass heading (BNO085) minus GPS course while sailing straight, averaged → the angle the
     puck is turned from the bow; re-learnt each time it's locked in, so the lid can stop at any angle.
   - Level: the "flat" heel/pitch offset from the first minutes at rest on the trolley/pontoon (and the cradle
     not being quite level on deck).
   - Magnetometer: run the BNO085's own calibration in the background; save it so it survives a power cycle.
   - GPS: nothing to calibrate, but do warm-start (save last fix + almanac) so it's ready when the boat hits the water.
   - Report all of it (orientation, twist, level, mag status) in the check-in so the app can show "puck 3 is
     under the thwart, calibrated" or warn when it isn't.
5. **Firmware from the dashboard → app → puck** — puck side ✅; server + app TO DO
   > **Done over Bluetooth (26 Oct):** the app fetches the `puck-N` release from GitHub and pushes it to the puck over
   > Bluetooth. The "TO DO" above is out of date.
   > **Superseded 26 Oct:** the puck no longer asks a dock for `/api/firmware/latest` over WiFi, and nothing is
   > relayed by a pocket dock or pushed "on the hotspot". The app fetches the `puck-N` release from GitHub and pushes
   > it over Bluetooth from the puck's screen; a new image is kept only once the app has authenticated with it (or it
   > has run two minutes with its sensors alive). The rollback rule stands.
   CI (`build-firmware.yml`) publishes `puck.bin` + `firmware.json` on every release `puck-N`. The puck asks the dock
   for `GET /api/firmware/latest` → `{"version","url"}` once an hour and updates itself, with rollback (a new image
   is only kept after it checks in with a dock). To do: the server serves that from an /admin upload, the app's
   pocket dock relays it.
   /admin: upload a `.bin` + version + notes; server serves `/api/firmware/latest`. The app shows
   "Puck 3 is on 1.2, 1.4 available — Update" on the Dock page and pushes it while the puck is on the pad /
   the hotspot (ESP32 OTA). Rule: keep the previous image and roll back if the new one doesn't check in
   within a minute — one bad build must not brick the club's pucks on a Saturday.
6. **App update button** ✅ (28 Sep)
   Every build is signed with the permanent key (GitHub secrets) and its build number is the run number, so
   the release tag `app-N` and the installed build match. The app checks the public releases feed (every 6 h,
   or Setup → About → Check), shows an "Update available" card with the release notes (the commit message)
   on Sessions and in Setup, downloads the APK and hands it to Android's installer (`app/lib/updates.dart`).
   One-off: phones with a throwaway-key build must uninstall once.
7. **2FA (TOTP) on accounts** — TO DO
   Authenticator-app codes, no SMS/email service; optional for sailors, on for the admin; admin can turn it
   off for someone who's lost their phone (from /admin, like a password reset).

8. **GDPR / keeping personal data tight** — started: privacy note added (1 Jan 2027); still to do: the rest below
   [PRIVACY.md](../PRIVACY.md) now describes what the server stores (account email and password hash, sign-ins,
   friends, puck keys, the audit log, GPS tracks, owner and crew names), where (the self-hosted NAS: SQLite and
   files), who can see what, and how to export or delete an account. Still to do: show the note in the app and on
   the server; check that emails only reach people who should see them (the friends list includes emails on
   requests not yet accepted); encrypt backups and keep a copy off the NAS; keep the data folder off any shared
   NAS share; decide how long the audit log is kept (nothing deletes old entries, and it keeps emails after an
   account is deleted).
   The server holds names, emails, password hashes and GPS tracks (which are personal data too: where
   someone was, when). To do: a short privacy note in the app and on the server (what's kept, why, who sees
   it); emails never leave the server (already: the API only sends names) and never appear in the viewer,
   logs or the audit trail beyond what the admin needs; **delete my account** in the app and /admin that
   removes the account *and* their tracks (or hands club tracks to the club); **export my data** (a zip of
   your tracks + account details); a friend can only see your email if you've accepted them; keep the
   Cloudflare-fronted server HTTPS-only, back-ups encrypted, and the SQLite/data folder off any shared NAS
   share. No third-party analytics or trackers, so nothing to consent to beyond the account itself.

9. **Make it fun / useful — picked 27 Sep, in this order** ✅ (28 Sep; all five, phone side; server computes the same stats)
   1. **Personal bests**: when a session lands, a toast + card — "Fastest average this year", "Longest sail
      ever", "New top speed". Stats already has the numbers; keep a small `bests.json` per person.
   2. **Offline maps**: cache map tiles for your venues (a few zoom levels round each) so the tablet works
      with no signal at the club; "Download this venue" in Setup.
   3. **Share card**: a PNG of the track on the map + date/venue/miles/top speed/average, straight to WhatsApp
      via the Android share sheet.
   4. **Streaks & badges**: sailed N weekends running, 100 nm month, first 6 kn, dawn sail, most miles at a
      new venue, first capsize (heel > 80° for 10 s — the IMU knows). All from data already logged.
   5. **Wind vs speed**: upwind / downwind averages and bests, best 30-s VMG, most heel and capsizes (heel > 80°
      for 10 s), and a table by wind strength — from the day's weather (meta.weather, so pull it in on Replay)
      and the puck's heading and heel. `server/stats.py` and `app/lib/dock/stats.dart` compute it identically.
   Also: `app/lib/dock/badges.dart` (bests + 17 badges), `app/lib/dock/tiles.dart` (tile cache served at
   `/tiles/<layer>/z/x/y` by the phone's dock; the in-app viewer uses it), `app/lib/share_card.dart`.

Done 28 Sep, security: login/sign-up rate limits (accounts.py), Watchtower auto-updates the server image,
nightly backups to ./backups on the NAS (still to do: a copy off the NAS — the NAS's own backup app to the
PC or cloud). Still open: the update button needs the repo public (or a separate public releases repo).

Also still on you: add the GitHub signing secrets; scope Cloudflare Access to `/admin` only so the app can
create accounts.

## 26 Oct — Bluetooth only (firmware + app 0.18.0)

Decision: a puck belongs to one person and talks to that person's phone over Bluetooth, full stop. No WiFi in the
puck (no hotspot, no setup AP, no dock check-in); the club dock Pi is out of scope (a tablet running the app does
the same job). Sharing still goes phone → server as before.

- **Firmware** (`firmware/puck`): WiFi, web server, captive portal and `page.h` gone (main.cpp 1180 → ~815 lines).
  `ble.h`: `hello` carries a nonce, `auth` = HMAC-SHA256(key, nonce) — the key never goes over the air; everything
  but hello is refused (and the link dropped) until then. `tracks` / `get <name> [offset]` streams the raw `.wbt` on a
  new data characteristic with CRC-32 of the part and of the whole file; `done <name>` deletes. Pairing window: no key
  = open; 6 s hold = open 10 min (`p` on serial); a different key wipes the tracks. The advert carries 2 bytes of
  SHA-256(key) and the number of tracks waiting, name in the scan response (the 128-bit UUID fills the 31-byte advert —
  this is why the first BLE build was invisible). Commands run on `loop()` (the NimBLE task's 4 KB stack overflowed on
  `statusJson()` and crashed the puck on first connect). 7.5–15 ms connection interval. `forget` on serial drops the key.
- **App 0.18.0** (`app/lib/puck/`): `wbt.dart` decodes `.wbt` to the CSV the dock writes; `puck_ble.dart` scans by
  service UUID, matches the owner hash against the keys this phone holds (`MyPuck.key`, kept now), does hello/auth,
  pulls tracks with resume + CRC; `puck_pull.dart` empties a puck into Sessions and clears it; `puck_watcher.dart`
  does that by itself every 90 s while the app is in front (only connects when the advert says tracks are waiting).
  Set up a puck is number + auto-record + Connect; the puck screen has Get its tracks, live speed/heel/pitch, flip.
  Hotspot settings, `puck_wifi.dart`, `android_src/MainActivity.kt`, the Dock page and "See them check in" are gone;
  the pocket dock is loopback-only and only serves the viewer (and the demo pucks).
- **Same phone, set up again**: the existing key is kept (no wipe). **New phone / new owner**: hold 6 s, Set up a
  puck, new key, tracks wiped. **Lost / sold**: Forget in the app revokes the key on the server; the puck keeps the
  dead key until someone re-pairs it.
- Still to prove on the bench: first auth, a 1 MB track over BLE (expect 20–40 kB/s), the watcher picking a puck up
  on the pad, a BLE firmware update onto this build.

## 10 Nov — battery first, and a tidy (firmware + app 0.19.0)

After a read-through of the whole puck path. Rule for the firmware from here: never miss a sail, then battery.

- **Resting** (`firmware/puck/src/main.cpp`): off the pad, not recording, nothing tilted or under way for 3 minutes
  (and the GPS has had a first fix): GPS to standby, IMU from fusion down to the bare accelerometer at 5 Hz, BLE
  stays up. A 3° tilt or a 0.2 g knock ends it; GPS hot-starts; the rest position is kept so sailing off still
  starts a track, the pre-roll ring is cleared so nothing stale gets in. Never while recording. A tilt wake does
  not reset the auto-off clock (a boat rocking on a trailer must still let the puck sleep). On the pad it rests
  the same way after a minute. LED: one short blink every 4 s. Status has `resting`.
- **CPU at 80 MHz** (was 240), GPS navigation rate = logging rate, compass report 1 Hz once the twist is learned.
- **Measured, not guessed**: `since_full_s` in status (seconds awake off the pad since it last sat full; RTC
  memory, dropped by a part-way top-up). The puck screen turns that into "22% used in 2 h 10 min, about 10 h a
  charge". Nobody has put a meter on the puck yet: the mA figures in the chat were estimates.
- **Not yet**: true wake-on-motion from deep sleep needs the BNO085's INT pin wired to a GPIO (v2 board); then
  the puck never needs its button.
- Phone clock (`time <ms>` after auth) until the GPS has its own; `crc <name> <bytes>` so the app can carry on a
  pull that was cut off; button-hold blinks no longer block the loop; local builds call themselves
  `dev-<commit>` (`version.py`); `bleLastActivity` gone.
- **App 0.19.0**: `PuckLink` (a real lock: the puck screen and Set up a puck wait for a background pull, the
  watcher skips a turn) replaces the `busy` flag; commands on one connection queue instead of colliding; the puck
  screen refreshes every 2 s while it's in front; settings folded into one section; partial tracks kept across
  connections (`TrackBuffer`); a strip across the top and a line at the bottom when tracks come over in the
  background; Your pucks card now updates itself (it was a const child and never rebuilt). Tablet and landscape:
  a navigation rail instead of the bottom bar from 720 dp, and page content in a centred 720 dp column
  (`PageList`). Tests for the .wbt decoder, the CRC and the lock (`app/test/puck_test.dart`).
- Decided against: erasing after replying on a key change (the old owner's tracks must be gone before the new
  owner is told "saved"; the app waits 30 s instead).
- **Road rule** (same PR): > 30 kn held 20 s = in a car. No auto-record, the track that began with the drive is
  binned (one older than 3 min is closed and kept), no activity credit so the puck can sleep; clears 5 min after
  the last road speed. Button-started tracks exempt. Raised when wake-on-motion for v2 came up: that needs this
  plus a venue list before it's usable (a bag or a car would wake it otherwise).
- **Replay on a phone and a tablet** (same PR, `viewer/index.html` + the app's home screen). Checked by rendering the
  viewer in headless Chromium at phone and tablet sizes (map height on an upright phone 523 → 619 px; on its side
  158 → 263). In the app Replay always has the whole screen (the app hides its bars; "← Sails" is a control on the
  map; Full screen is gone from the app's copy). The bar is Play / clock / speed / Boat cards / Stats & tools / More,
  with chart, trails, loop and fit behind More on a phone. "Big screen" is now **Boat cards** / **Map only**: a
  tablet opens on the cards and remembers the choice; a phone follows the way it's held (upright = map, on its side
  = cards beside the map) until the button says otherwise. Cards on a phone open out on a tap. Speed and chart type
  are remembered. Stats & tools slides over the map in the cards view too (it used to be unreachable there). A
  browser on the club PC is unchanged apart from the names: B and F still work.

## 31 Dec — review fixes (server, firmware, app 0.20.0, viewer)

A read-through of the whole thing against the Bluetooth-only design turned up bugs in every part. This round fixes
them. In plain English:

- **Sails that could be lost.**
  - A recording that never got a GPS fix never stopped; it does now.
  - Auto-record used to need the puck to have rested somewhere first, so a puck switched on in a moving boat missed
    the sail; it no longer does.
  - One bad file on a puck blocked every track behind it from coming over; the rest now come over regardless.
  - Demo mode swallowed real tracks: a puck pull or a phone recording made while the demo was on went into the demo
    data and was wiped on leaving it. Real sailing now always goes to the real store.
  - One corrupt byte in a puck's track lost everything after it; the rest of the track is now kept.
  - In the app: imported tracks show on the Sails tab and sync straight away; a recording under 10 fixes is no
    longer saved as a track nobody can replay; leaving Set up a puck half-way lets go of the puck; "Try the demo
    meanwhile" no longer stops the wait for your account to be approved.
- **Server security.**
  - Uploads can no longer be steered to a path outside the session folder.
  - The open puck check-in route is gone (nothing should be able to write to the server without signing in).
  - One unreadable track no longer breaks the session list for everyone.
  - Private sails no longer leak through the lists and totals other people see.
  - Sign-in tokens now expire rather than working for ever.
  - The lock-out through the password-guessing brake is fixed.
- **Numbers.**
  - **Distance** is counted in hops of at least one second, the same rule in the server, the app and the viewer.
    Adding every point-to-point hop at 5–10 Hz counted GPS jitter as miles (the demo's 10 Hz pucks read 20 nm for a
    5.4 nm sail). A 1 Hz track gives the same answer as before.
  - **Wind is per session.** The viewer kept one wind direction for everything, so a session with no saved weather
    was analysed with the last session's wind. A session now opens on the wind you set for it, else its saved
    weather, else none (no tacks/gybes split, VMG or upwind/downwind numbers until it's set or fetched).
  - **Long tracks load.** A track of about 125,000 points or more was skipped by the viewer ("Maximum call stack
    size exceeded").
  - Also in the viewer: Remove on a boat stays removed; a file that can't be read is reported once, not every 20 s;
    the replay doesn't leap ahead after the screen was off, and nothing runs while the page is hidden; race and gun
    times after midnight are kept; four boat cards fit a 1280×800 tablet.
- **The dock clear-out.** The Dock page (`viewer/dock.html`), the `/dock` route on the server and in the app, the
  Dock tab and puck badge in the viewer, the WiFi and fleet settings, the copy of the page in the APK and
  `setup.ps1`'s leftovers from the WiFi set-up are all gone. README, BUILD.md and this file say Bluetooth where they
  said WiFi.
- **Still open:** asking for Android's notification permission before the first recording (13 and later hide the
  "WakeBack is recording" notification without it; the recording itself carries on) needs a permissions plugin the
  app doesn't have yet. **Done 1 Jan 2027:** the app now asks, using `permission_handler`; recording carries on if
  it's refused.
