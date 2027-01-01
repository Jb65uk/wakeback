# Privacy note

*What the WakeBack server keeps about you, who can see it, and how to get a copy or have it deleted. Written from what the code does (1 Jan 2027). This is a plain description, not legal advice.*

## Where it lives

WakeBack's server is self-hosted: it runs in Docker on the owner's own NAS (a home server), reached over HTTPS through a Cloudflare tunnel. Nothing is sent to a WakeBack company or a cloud service run by anyone else.

- **Accounts:** `data/wakeback.db`, a SQLite database.
- **Sailing:** `data/sessions/<date>_<venue>/`, one folder per sailing day and venue, with one CSV or GPX file per track plus small JSON files beside them.
- **Venues:** `data/venues.json`.
- **Backups:** the compose file's backup container writes a nightly `wakeback-YYYY-MM-DD.tar.gz` into `./backups` on the same NAS and keeps the last 14. A copy kept off the NAS is still to do.

The phone app also keeps your sails on the phone itself.

## What the server stores

**Your account** (`users` table): your email, your name, a hash of your password (never the password itself), your role (sailor or admin), whether the account is active, pending or disabled, when it was created and your last sign-in.

**Sign-ins** (`tokens` table): a hash of each sign-in token, when it was made, when it was last used, and the device name the app sent. A sign-in not used for a year runs out.

**Friends** (`friends` table): who asked whom, and whether it was accepted.

**Password resets** (`resets` table): a request, and a hash of the one-day code the admin gives you.

**Puck keys** (`pucks` table): a hash of each key, which account and puck number it belongs to, its label, when it was issued, when it was last seen and the firmware version.

**The audit log** (`audit` table): sign-ups, sign-ins, refused sign-ins (with the caller's address, an IPv6 address rounded to its /64), uploads, deleted tracks, sharing changes, friend changes, password changes and resets, admin changes, data exports and account deletions, each with a time and usually the email of who did it. Nothing in the code deletes old entries.

**GPS tracks:** the recorded positions, times, speeds and headings, plus heel and pitch from a puck. A track shows where someone was and when, so it is personal data too.

**Beside each track:** in `owners.json`, the owner's name and email, whether the track is shared with friends or private, and the boat. In `crew.json`, the sailor's name for each boat or puck that day. Also the day's races, marks, start and finish lines, corrections and saved weather.

## Who can see what

- **You** see your own tracks, and can change or delete them.
- **Friends** see your tracks that are shared with friends. A new sail is shared with friends by default; you can make any one private.
- **Private** tracks are hidden from friends and from other sailors. The admin can see them, but private sails stay off the league for everyone, the admin included.
- **Tracks with no owner** (for example from before accounts) can be seen by everyone signed in.
- **Other sailors** who aren't your friends don't see your tracks.
- **Emails:** the friends list gives each side the other's name and email, including requests not yet accepted. Track lists only show owners' emails to the admin.
- **The admin** can see all accounts and tracks, and the audit log, from `/admin`.

## Getting a copy, or deleting it

- **Export my data:** in the app, **You → Your data → Export my data** (or `GET /api/me/export` while signed in). You get a zip with `account.json` (your name, email, role, dates, friends' names and puck numbers, and a list of your tracks) and `tracks/` (every track you own, as recorded).
- **Delete my account:** in the app, **You → Your data → Delete my account**, which asks for your password (`DELETE /api/me`). It deletes your account, your sign-ins, friendships and puck keys, and every track you own, along with the owner and sailor records kept for them. It can't be undone. The admin account can't delete itself this way.
- **If the admin deletes an account** from `/admin`, the account goes but its tracks stay on the server as tracks owned by name, with the email taken off them.
- Copies in the nightly backups stay until those backups are rotated out (up to 14 days).
- The audit log keeps its entries, including emails, after an account is deleted.

## Outside services

There is no analytics or tracking built in. To draw maps and fetch wind, the viewer and app ask map and weather services for tiles and forecasts: OpenStreetMap, OpenSeaMap, ArcGIS satellite imagery and Open-Meteo. Like any web request, those requests show the service the caller's internet address and which map area or place was asked for.

## Still to do

From the roadmap's privacy stage: show this note in the app and on the server, check that emails only reach people who should see them, encrypt backups, and keep the data folder off any shared NAS folder.
