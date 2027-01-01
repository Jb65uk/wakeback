# WakeBack

GPS WakeBack pucks for dinghy racing: log where you sailed, how fast and how heeled, then overlay everyone's tracks and replay the race on a projector or train against yourself.

How it fits together: a puck belongs to one person and talks only to that person's phone, over Bluetooth. The phone app keeps the sails and syncs them to a home server (this repo's Flask server in Docker, behind a Cloudflare tunnel), which is where friends see each other's sailing. There is no WiFi in a puck and no club dock any more.

```
wakeback/
├── viewer/index.html     the replay viewer, one file; works on its own or served by the server (and inside the app)
├── viewer/admin.html     the admin page (/admin): users, tracks, puck keys, log of changes
├── viewer/record.html    record a sail with the phone's own GPS in the browser (/record)
├── app/                  Android phone/tablet app: your pucks over Bluetooth, your sails, this same viewer (see app/README.md)
├── docs/ROADMAP.md       where this is heading: your own sailing, friends, events
├── PRIVACY.md            what the server keeps about you, who sees it, and how to export or delete it
├── server/app.py         the server (Flask): sessions, uploads, venues
├── server/accounts.py    accounts, friends, sharing, puck keys, admin (SQLite)
├── server/stats.py       per-track numbers, your totals and the league
├── Dockerfile, docker-compose.yml, .dockerignore   the server as a container (NAS), with updater and backup
├── tools/gen_fake_data.py    makes demo sessions in the exact puck CSV format (data/sessions is generated, not in git)
├── tools/fake_puck_upload.py uploads a made-up puck track to the server, the way the app's sync does (the other tools share its upload())
├── tools/test_server.py      end-to-end checks of the server on a throwaway copy
├── tools/test_race_suggest.mjs  checks the viewer's race suggestions against made-up fleets
├── data/sessions/<date>_<venue>/  one folder per session (sailing date + venue), one file per boat
├── BUILD.md              build one puck on a breadboard: shopping list, wiring in stages, first track
├── hardware/carrier/     60 mm carrier PCB: Gerbers for JLCPCB, previews, assembly notes, generator
├── hardware/case/        3D-printed puck case: base, screw lid (O-ring), GPS shelf, deck cradle. STLs + generator
└── firmware/puck/        the puck firmware: auto-record, Bluetooth to the owner's phone (set-up, tracks, updates), sleep
```

## Quick start (VS Code)

1. Open this folder in VS Code. Install the recommended extensions when prompted.
2. `Terminal > Run Task > Install requirements` (or `pip install -r server/requirements.txt`).
3. `Run Task > Generate fake data`: `data/sessions` isn't in git, this makes the two demo days.
4. Press F5 with **Run server** selected, then open http://localhost:5000.
5. The panel shows two demo sessions from the fake data: click **Sun 20 Sep, Southport SC** to load Sunday (three pucks plus Steve's phone, two races back to back in one log), press **Play**, then **B** for the big-screen projector view.
6. The course is already laid for the demo day (three marks, left to starboard). Under Races, WakeBack offers the likely races it found in the tracks: tick them and press **Add selected** (or press **Suggest races** to look again). Pick **Race 1**, then **Estimate** next to Wind. Tap **Tacks & gybes** under a boat, then filter to Tacks or Gybes, sort Worst first, and tap any one to jump the replay there.
7. `Run Task > Upload a puck track (training session)` to watch a session appear in the list, uploaded the way the app's sync sends one.

Checks: `python tools/test_server.py` and `node tools/test_race_suggest.mjs`.

No server? Just open `viewer/index.html` in a browser and drag files from `data/sessions/` onto it. Everything works except the sessions list and shared names.

No puck? Open **/record** on a phone: it records a sail with the phone's GPS in the browser, saves it on the phone, and sends it to the server (sign in on the viewer first when accounts are on). The viewer's sign-in box links to it.

## Pucks, the phone and the server

- **A puck talks only to its owner's phone, over Bluetooth LE** (since 26 Oct 2026). Set-up, calibration, pulling
  the tracks off it and firmware updates all go that way (`firmware/puck/src/ble.h`, `app/lib/puck/`). A puck holds
  a key issued to the owner's account and only answers a phone that can prove it holds the same key.
- **The server never hears from a puck.** There is no Dock page, no puck check-in and no WiFi to manage: the
  server stores sessions, runs accounts and friends, and serves this viewer. The club dock Pi is retired; a tablet
  running the app does that job.
- **Tracks reach the server from the app**, which syncs by itself when it's signed in.

Settings (environment variables):

| Variable | What | Default |
|---|---|---|
| `WAKEBACK_ADMIN` | your email: turns accounts on, and the account with this email is the admin (`/admin`) | off |
| `WAKEBACK_ADMIN_PASSWORD` | on a brand-new server: creates the admin account with this password at start-up (an existing admin is left alone) | none |
| `WAKEBACK_TRUST_PROXY` | `0`: don't believe the Cloudflare/proxy headers for the caller's address and https (they are only believed from the tunnel on the same machine or network anyway) | 1 |
| `WAKEBACK_ADMIN_RESET` | locked out? a new admin password, applied once at start-up; then remove it | none |
| `WAKEBACK_DEBUG` | `1`: Flask's debugger and auto-reload when run as `python server/app.py` (dev only) | 0 |
| `PORT` | the port `python server/app.py` listens on | 5000 |

## Phone / tablet app

`app/` is an Android app that keeps your sails on the device, runs the same API as the server on the phone
(loopback only) and shows this same viewer, so everything here works on a phone or tablet with no signal:

- **Pucks**: set up, levelled, emptied of their tracks and updated over Bluetooth. With WakeBack open, a puck
  of yours with tracks waiting is emptied by itself.
- **Record** with the phone's own GPS when there's no puck.
- **Sync happens on its own** when you're signed in: new sails go up, yours and your friends' come down. The
  cloud on the Sails tab shows how it went and opens the detail (a course that differs, the server's own viewer).
- Build it on Windows with `app/setup.ps1` (see `app/README.md`), or let GitHub build the APK.

The viewer knows when it's inside the app (`window.WakeBackApp`) and hands the GPX download and the way back
to the app; in a browser it behaves exactly as before.

## Viewer features

- Replay all boats on one clock, live speed/heel/pitch/VMG cards, 60 s trails, heading arrows
- Colour tracks by boat or by speed; satellite or OpenSeaMap chart base
- Races: split a day into time windows by hand (11:00–12:00, 12:00–13:30) or from the suggestions WakeBack works out from the tracks (boats milling about, then setting off together, then stopping; nothing is added until you tick it); stats, tacks, chart and replay all follow the selected race, and races are saved with the session
- Wind direction typed in, estimated from the beating headings, or from **Get weather** (Open-Meteo: direction, speed and gusts for where and when you sailed, saved with the day, set per race, live on the map and big screen) → VMG, true wind angle, upwind/downwind averages, wind arrow on the map
- Tacks, gybes and mark roundings told apart, each with speed before/min, time back up to speed and metres lost; averages for each (tack loss, gybe loss, mark loss); click any one to jump the replay there
- Course marks: add them on the map, drag to adjust, set each to port (red) or starboard (green). Set per race, so a moved windward mark between races is fine. With marks placed, roundings are found at the real marks on any course shape (reaches included), and a rounding the wrong way is flagged
- Start and finish lines: tap the committee boat end then the pin end, drag to adjust; a line can be start, finish or both. With the gun time (typed, or estimated from the fleet) you get each boat's start: seconds late, distance back and speed at the gun, which end, and OCS (over early, and whether they went back). The finish gives order, elapsed time and gap to first. Saved per race with the marks
- Port tack red, starboard tack green: colour tracks "By tack", wind-angle chart and cards use the same colours, and the list shows which tack each manoeuvre ended on
- Wrong call? Change any tack/gybe/mark to something else, or "Not one"; corrections are saved with the session
- Align starts to race a mate from a different day or yourself from last week
- Big screen mode (B) for the projector: per-boat cards with your choice of data, loop replay, full screen (F)
- Puck numbers are fixed IDs (P3 is always P3, always the same colour); who sailed each puck is set per session, since pucks get handed out differently each time. Names you've used before pop up as suggestions
- Download all loaded tracks as one GPX to share

## Puck log format (what the server and viewer read)

The puck stores its tracks in its own compact binary form (`.wbt`, about 12 bytes a point; see `firmware/puck/src/track.h`). The app pulls those over Bluetooth and turns them into this CSV before saving or syncing them, one file per track, named `puck<N>_<HHMMSS>.csv`:

```
t_ms,lat,lon,sog_kn,hdg,heel,pitch
1758364200000,53.6503120,-3.0101890,4.62,067,-11.3,-0.8
```

- `t_ms` UTC epoch milliseconds from the GPS
- `sog_kn` speed over ground in knots (GPS Doppler)
- `hdg` degrees true; fused IMU heading when available, otherwise course over ground
- `heel` degrees, positive to starboard
- `pitch` degrees, positive bow up

Phone/watch GPX files are accepted too; they just lack heel and pitch.

## Server API

With accounts on, every route below except `/api/hello` needs a sign-in (bearer token or cookie); errors come back as `{"error": "..."}`. The app's own copy on the phone answers the same routes.

| Method | Path | What |
|---|---|---|
| GET | `/api/sessions` | list the sessions you can see: `[{"id":"2026-09-20_southport-sc","date","venue","venue_name","venue_new","files","count","races","owners":{"file":"name"},"sharing","boats","mine","stats"}]` (owners' emails are listed only for the admin, as `owner_emails`) |
| GET | `/api/sessions/<session>/<file>` | fetch one track (`.csv`/`.gpx` only; 404 if you can't see it) |
| POST | `/api/upload` | multipart `file` (+ optional `puck`, `owner_name`, `owner_email`, `visibility`, `boat`); filed under the date of its first timestamp and the venue of its first position → `{session, file, venue, venue_name}` |
| DELETE | `/api/sessions/<session>/<file>` | remove a track (its owner or the admin) |
| POST | `/api/sessions/<session>/tracks/<file>` | `{visibility: "friends"/"private", boat}` (owner or admin); the admin may also set `owner_email` |
| GET / PUT | `/api/sessions/<session>/races` | race windows for that day: `[{"name","start","end","gun","marks":[...],"lines":[{"kind":"start"/"finish"/"both","a":{lat,lon},"b":{lat,lon}}]}]`, times in epoch ms, a = committee boat end, b = pin |
| GET / PUT | `/api/sessions/<session>/meta` | whole-session marks, your corrections and the day's weather: `{"marks":[{"name","lat","lon","side":"port"/"stbd"}],"fixes":[...],"weather":{"src","lat","lon","got","pts":[[t_ms,dir,kn,gust],...]}}` |
| GET / PUT | `/api/sessions/<session>/crew` | who had which puck that day: `{"puck3": "Dave"}` |
| | | races, meta and crew: 404 unless the session exists and you can see a track in it; PUT needs you to own a track in it (or be the admin) |
| POST | `/api/sessions/<session>/move` | `{"venue": id}`: a session filed at the wrong venue; merges into that venue's session for the day (every track's owner, or the admin) |
| GET / POST | `/api/venues` | list venues / add one `{"name","lat","lon","radius_m"}` (an `id` that already exists is returned as-is, for sync) |
| PUT | `/api/venues/<id>` | name an automatic "New venue near …" (anyone); rename or move a named venue (admin, when accounts are on) |
| GET | `/api/sailors` | every name used in a session you can see (for the name picker) |
| GET | `/api/stats` | your totals: `?period=month/year/all`, `?boat=Solo 5843` |
| GET | `/api/league` | you and your friends ranked: `?period=`, `?cls=Solo` |
| GET / DELETE | `/api/me/export`, `/api/me` | your data as a zip / delete your account and tracks (`{password}`) |
| POST | `/api/auth/signup`, `/login`, `/logout`, `/status`, `/password`, `/forgot`, `/reset` | accounts (see `server/accounts.py`); 404 when accounts are off |
| GET | `/api/auth/me` | `{accounts, user, friends, pending_in, pending_out}` |
| GET / POST / DELETE | `/api/friends`, `/api/friends/request`, `/api/friends/<id>/accept`, `/decline`, `/api/friends/<id>` | friends |
| GET / POST / DELETE | `/api/pucks/keys`, `/api/pucks/keys/<id>` | your puck keys: issue one for puck N (shown once), revoke one |
| GET / POST / PUT / DELETE | `/api/admin/users`, `/api/admin/users/<id>`, `/api/admin/settings`, `/api/admin/audit`, `/api/admin/resets`, `/api/admin/pucks` | the admin page's routes |
| GET | `/api/hello` | server time; the app uses it to confirm it has found a WakeBack server |

Gone with the dock (31 Dec 2026): `/dock`, `/api/pucks/checkin`, `/api/dock/status` and the `/api/wifi/...` routes. Pucks never talk to the server.

## On a NAS (or any Docker box): accounts, friends, admin

GitHub builds the server as a container on every change: `ghcr.io/jb65uk/wakeback-server:latest`.
Use `docker-compose.yml` from this repo (on a Ugreen NAS: Docker → Project → Create, paste it). It
listens on port 5090 and keeps everything in a `data` folder next to the compose file. Put it on the
internet with a Cloudflare tunnel public hostname pointing at `http://<nas-ip>:5090`. The compose file also
runs Watchtower, which checks GitHub every 30 minutes and swaps in a newer server image by itself, so the
NAS keeps up with the app without you touching it (put Cloudflare Access in front of `/admin` only, not the
whole site, or the app can't sign in), and a nightly backup container that writes `backups/wakeback-<date>.tar.gz`
(last 14 kept) — point the NAS's own backup or cloud sync at that folder so a copy leaves the building.
Password guessing is braked: 8 wrong tries on an email or 20 from one address in 10 minutes and that
login is refused for a while (a 429; the app says "Too many tries").

Set **`WAKEBACK_ADMIN`** to your email and accounts switch on:

- Everyone signs in (the app, or the viewer in a browser). New sign-ups wait for approval unless
  **Auto-approve** is on. The account with the admin email is the admin.
- **`/admin`** (admin only): approve/disable users, reset passwords, the auto-approve switch, every
  track (owner, sharing, remove), and a log of changes. Put Cloudflare Access on just this path if you like.
- Friends see each other's sails unless a sail is set **private**. The admin sees everything.
- Storage: `data/wakeback.db` (users, friends, tokens, log); who owns each track and its sharing
  live in the session's `owners.json`, so the phone app and the server keep the same files.

Without `WAKEBACK_ADMIN` (a laptop demo, or the app's own copy on the phone) there are no logins and everything is visible.

## Without Docker (a Pi or a PC for the club-house projector)

Same server: run it with gunicorn as the Dockerfile does (`gunicorn --workers 1 --threads 8 --bind 0.0.0.0:5000 --chdir server app:app`), never `python server/app.py` with `WAKEBACK_DEBUG=1` on a machine other people can reach, and point a browser in kiosk mode at it for the projector. It is only ever a viewer and a store: pucks don't join it, and tracks arrive from the app's sync (or **Add tracks** in the viewer).

## Privacy

What the server keeps about you, who can see it, and how to export or delete it: [PRIVACY.md](PRIVACY.md).

## Later list

Agreed, not built yet. Roughly in the order they'd make sense. The bigger direction (your own puck and phone, friends, events) is in `docs/ROADMAP.md`.

1. **Puck firmware, the parts still to do** (what's built is in `firmware/puck/README.md`: auto-record, the road rule, resting, Bluetooth to the owner's phone with a key per puck):
   - **Travel-proof, further:** needs boat-like heel/pitch rocking, not car motion; only records near known venues (the app asks "new venue?" first time somewhere new); a travel mode set from the app that sleeps until it's next put on a pad (long trips, flying).
   - The server double-checks on upload and drops anything with road speeds or no boat motion.
   - True wake-on-motion from deep sleep (v2 board), so a full charge lasts weeks in a bag.
2. **Up to 16 pucks**: 16 distinct colours (no red/green), compact one-row-per-boat projector view, stress test with a fake 16-boat race, bigger pad tray and power supply.
3. **Weather from the SSC station** when it's running (log direction/speed every few seconds with a timestamp) for real shifts, lifts and headers — same `meta.weather.pts` format as Open-Meteo, just finer.
4. **Offline map backgrounds** on the server's viewer too (the app already keeps the tiles for your venues), so a club-house PC works without internet.
5. **Leg analysis**: with marks placed, split each race into legs and show who gained or lost on each beat and run.

Done and gone from this list: weather (Open-Meteo, **Get weather**), the home server with accounts and friends (the NAS section above, which replaced the read-only public copy idea), nightly backups (the compose file's backup container).
