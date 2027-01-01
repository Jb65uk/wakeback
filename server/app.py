#!/usr/bin/env python3
"""WakeBack server.

Runs in Docker on the NAS (gunicorn), or on your laptop for development. Pucks talk to their owner's phone
over Bluetooth; the phone app (and the browser) talk to this. It:
  - serves the viewer at /, the admin page at /admin, the phone recorder at /record
  - lists sessions (folders of track files) at /api/sessions
  - serves track files from data/sessions/<date>_<venue>/<file>
  - accepts uploads from the app and browsers at POST /api/upload (multipart, field "file")
  - stores who sailed which boat, per session, at /api/sessions/<session>/crew
  - files each track under a session = sailing date + venue ("2026-09-20_southport-sc"), with the venue
    found from where the track starts (data/venues.json), and records its owner (whose puck/phone sent
    it) separately from the sailor (who was in the boat)

Run:  python server/app.py            (http://localhost:5000)
"""
import os, re, json, math, threading, time, shutil, uuid
from datetime import datetime, timezone
from flask import Flask, request, jsonify, send_from_directory, abort, g
from flask.json.provider import DefaultJSONProvider
from werkzeug.exceptions import HTTPException
import accounts, stats as trackstats
from accounts import require_user, current_user, can_see, can_edit, friend_emails, is_admin
from stats import read_json, write_json

# ---------- settings (environment) ----------
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')
SESSIONS = os.path.join(DATA, 'sessions')
VIEWER = os.path.join(ROOT, 'viewer')
VENUES = os.path.join(DATA, 'venues.json')
DEBUG = os.environ.get('WAKEBACK_DEBUG', '0') == '1'             # Flask's debugger: dev only, never on a server people can reach
MAX_UPLOAD = 64 * 1024 * 1024    # a whole day at 10 Hz is about 30 MB of CSV; anything bigger isn't a track
lock = threading.Lock()   # one process (gunicorn --workers 1): this keeps the JSON sidecars consistent


def _no_const(name):
    raise ValueError(f'{name} is not JSON')


def _finite(text):
    x = float(text)
    if not math.isfinite(x): raise ValueError('number too big')
    return x


class StrictJSON(DefaultJSONProvider):
    """JSON coming in may not hold NaN, Infinity or a number too big to hold (1e999): none of them can be
    stored and read back, and one in a saved course would break the page for everyone. Such a body counts
    as no body at all, so the route answers 400 as for any other rubbish."""
    def loads(self, s, **kw):
        kw.setdefault('parse_constant', _no_const); kw.setdefault('parse_float', _finite)
        return super().loads(s, **kw)


app = Flask(__name__, static_folder=None)
app.json = StrictJSON(app)
app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD
accounts.init(DATA)
accounts.ensure_admin()
accounts.apply_admin_reset()
app.register_blueprint(accounts.bp)


@app.after_request
def no_sniffing(resp):
    """Browsers take our word for what a file is, rather than guessing from its contents."""
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    return resp


@app.errorhandler(HTTPException)
def api_errors(e):
    """API errors as JSON ({"error": "..."}), like the phone app's dock; pages keep Flask's HTML."""
    if request.path.startswith('/api/'):
        return jsonify(error=e.description if e.description and not e.description.startswith('The ') else e.name), e.code
    if e.code == 404 and request.method in ('GET', 'HEAD') and 'text/html' in request.headers.get('Accept', ''):
        return NOT_FOUND_PAGE, 404, {'Content-Type': 'text/html; charset=utf-8'}
    return e


NOT_FOUND_PAGE = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Not found · WakeBack</title><link rel="icon" href="/favicon.ico">
<style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#13293A;color:#EAF2F5;font-family:Barlow,system-ui,-apple-system,'Segoe UI',sans-serif}
main{max-width:420px;padding:32px 24px;text-align:center}
img{width:72px;height:72px}
h1{font-size:28px;margin:16px 0 8px}
p{color:#8FAAB8;line-height:1.5;margin:0 0 22px}
a{display:inline-block;background:#FFC72C;color:#13293A;font-weight:600;text-decoration:none;padding:10px 18px;border-radius:6px}
</style></head>
<body><main><img src="/favicon.ico" alt="">
<h1>That page isn't here</h1>
<p>The link may be old or mistyped. Your sessions and replays are on the main page.</p>
<a href="/">Back to WakeBack</a>
</main></body></html>
'''


@app.errorhandler(Exception)
def api_crash(e):
    """A bug in an API route: the phone app expects JSON, not Flask's HTML error page. The traceback goes to the log."""
    if isinstance(e, HTTPException) or not request.path.startswith('/api/'): raise e
    app.logger.exception('Unhandled error in %s %s', request.method, request.path)
    return jsonify(error='Something went wrong on the server'), 500


# ---------- small helpers ----------
SAFE_RE = re.compile(r'^[A-Za-z0-9._ -]+$')
PUCK_RE = re.compile(r'puck[_ -]?(\d+)', re.I)
PUCK_FIELD_RE = re.compile(r'^puck[_ -]?\d{1,2}$', re.I)     # the upload form's "puck": only ever this, it goes on a file name
SESSION_RE = re.compile(r'^(\d{4}-\d{2}-\d{2})(?:_([a-z0-9-]+))?$')
UNKNOWN_VENUE = 'unknown'


class _Safe:
    """Allowed day/file names. Also refuses "." and "..", so nothing outside data/sessions can be read or deleted."""
    def match(self, s): return SAFE_RE.match(s) if s not in ('.', '..') else None
SAFE = _Safe()


def is_track(name):
    """Only CSV and GPX files are tracks; the JSON sidecars next to them are never served or deleted as one."""
    return name.lower().endswith(('.csv', '.gpx'))


def puck_of(fname):
    """'puck3' from a file name like puck3_174500.csv or Puck 03.gpx, else None."""
    m = PUCK_RE.match(fname or '')
    return f'puck{int(m.group(1))}' if m else None


def valid_pos(lat, lon):
    return -90 <= lat <= 90 and -180 <= lon <= 180


def session_tracks(d):
    return sorted(f for f in os.listdir(d) if is_track(f))


def owners_of(day):
    """owners.json for a session as {file: {name, email?, visibility, boat?}}, anything odd dropped."""
    raw = read_json(os.path.join(SESSIONS, day, 'owners.json'), {})
    return {f: o for f, o in raw.items() if isinstance(o, dict)} if isinstance(raw, dict) else {}


def iter_sessions():
    """Every session folder, newest first: (day, folder, date, venue id)."""
    for day in sorted(os.listdir(SESSIONS), reverse=True):
        d = os.path.join(SESSIONS, day)
        m = SESSION_RE.match(day)
        if m and os.path.isdir(d): yield day, d, m.group(1), m.group(2) or UNKNOWN_VENUE


def session_dir(day):
    """The folder for a session; 400 for a bad name, 404 if there's no such session (never makes one)."""
    if not SAFE.match(day): abort(400)
    d = os.path.join(SESSIONS, day)
    if not os.path.isdir(d): abort(404)
    return d


def my_friends():
    """The caller's friends' emails, looked up once per request."""
    if not hasattr(g, 'friends'): g.friends = friend_emails(current_user())
    return g.friends


def inside(path, folder):
    """Is this path really inside that folder, once every ".." and link is followed?"""
    return os.path.realpath(path).startswith(os.path.realpath(folder) + os.sep)


def key_tracks(key, files):
    """The tracks a sailor's name or a correction is about. They're kept per session under the file's name, or
    under "puck3" for a puck's files (so one name covers both of a puck's files that day)."""
    return [f for f in files if f == key or puck_of(f) == key]


class View:
    """One session as this caller may see it. A session folder is shared by everyone who sailed there that day,
    friends or not, so everything in it that is about one track (the sailor's name, corrections to its tacks)
    is only for the people who may see that track."""
    def __init__(self, day):
        self.day, self.d = day, session_dir(day)
        self.files, self.owners = session_tracks(self.d), owners_of(day)
        self.all = not accounts.ENABLED or is_admin()          # the admin (or no accounts): everything
        user = current_user(); friends = my_friends() if not self.all else set()
        self.seen = set(self.files) if self.all else {f for f in self.files if can_see(self.owners.get(f), user, friends)}
        self.mine = set(self.files) if self.all else {f for f in self.seen if can_edit(self.owners.get(f))}

    def sees(self, key):
        """May they see what's kept under this key? Only if they can see every track it is about."""
        if self.all: return True
        t = key_tracks(key, self.files)
        return bool(t) and all(f in self.seen for f in t)

    def edits(self, key):
        """May they change it? It has to be about a track of their own as well."""
        return self.all or (self.sees(key) and any(f in self.mine for f in key_tracks(key, self.files)))

    def course_is_theirs(self, what):
        """May they change or remove something already saved for this day (what: 'races', 'marks', 'lines',
        'gun' or 'weather')? Adding is always fine for someone with a track here; this is about undoing someone
        else's work. Yes if there is nobody here they can't see (friends share a day's course, as ever), if
        they saved it themselves, or if it was saved by someone whose track here they can see. Not if it was
        saved by a stranger who happened to sail here the same day."""
        if self.all or set(self.files) <= self.seen: return True
        by = read_json(os.path.join(self.d, 'edits.json'), {})
        by = str(by.get(what) or '').lower() if isinstance(by, dict) else ''
        if not by or by == current_user()['email']: return True     # (not recorded: saved before the server kept note)
        theirs = [f for f in self.files if str((self.owners.get(f) or {}).get('email') or '').lower() == by]
        return not theirs or any(f in self.seen for f in theirs)

    def note_course(self, whats):
        """Remember who saved these parts of the day (edits.json), for course_is_theirs. Call with `lock` held."""
        if not accounts.ENABLED or not whats: return
        p = os.path.join(self.d, 'edits.json'); by = read_json(p, {})
        if not isinstance(by, dict): by = {}
        for w in whats: by[w] = current_user()['email']
        write_json(p, by)


def session_access(day, edit=False):
    """The session as this viewer may see it, if they may see a track in it (or change one, with edit); otherwise
    404 (or 403 when they can see it but not change it). The admin may do anything; without accounts, anyone may."""
    v = View(day)
    if v.all: return v
    if not v.seen: abort(404)
    if edit and not v.mine: abort(403, 'Only the owner of a track here (or the admin) can change this session')
    return v


def forget_track(d, name):
    """A track has gone: its owner record, and the sailor's name and corrections kept for it, go too (so they
    can't turn up on someone else's file of the same name later). Call with `lock` held."""
    op = os.path.join(d, 'owners.json'); owners = read_json(op, {})
    if isinstance(owners, dict) and name in owners: owners.pop(name); write_json(op, owners)
    left = session_tracks(d)
    gone = [k for k in (name, puck_of(name)) if k and not key_tracks(k, left)]
    cp = os.path.join(d, 'crew.json'); crew = read_json(cp, {})
    if isinstance(crew, dict) and any(k in crew for k in gone):
        for k in gone: crew.pop(k, None)
        write_json(cp, crew)
    mp = os.path.join(d, 'meta.json'); meta = read_json(mp, {})
    if isinstance(meta, dict) and isinstance(meta.get('fixes'), list):
        kept = [f for f in meta['fixes'] if not (isinstance(f, dict) and f.get('k') in gone)]
        if len(kept) != len(meta['fixes']): meta['fixes'] = kept; write_json(mp, meta)


def first_timestamp(path):
    """Read the first timestamp in a CSV (t_ms) or GPX (<time>) so a session is filed by sailing date, not upload date."""
    try:
        with open(path, 'r', errors='ignore') as f:
            head = f.read(4000)
        if path.lower().endswith('.gpx'):
            m = re.search(r'<time>([^<]+)</time>', head)
            return datetime.fromisoformat(m.group(1).replace('Z', '+00:00')) if m else None
        lines = head.splitlines()
        if len(lines) < 2: return None
        cols = [c.strip().lower() for c in lines[0].split(',')]
        ti = next((i for i, c in enumerate(cols) if c.startswith('t')), 0)
        v = float(lines[1].split(',')[ti])
        if v > 1e12: v /= 1000
        return datetime.fromtimestamp(v, tz=timezone.utc)
    except Exception:
        return None


def first_fix(path):
    """(lat, lon) of the first position in a CSV or GPX, to work out the venue."""
    try:
        with open(path, 'r', errors='ignore') as f:
            head = f.read(6000)
        if path.lower().endswith('.gpx'):
            m = re.search(r'<trkpt\b([^>]*)>', head)
            la = re.search(r'\blat="([-0-9.]+)"', m.group(1)) if m else None
            lo = re.search(r'\blon="([-0-9.]+)"', m.group(1)) if m else None
            return (float(la.group(1)), float(lo.group(1))) if la and lo else None
        lines = head.splitlines()
        cols = [c.strip().lower() for c in lines[0].split(',')]
        la, lo = cols.index('lat'), cols.index('lon')
        for ln in lines[1:]:
            c = ln.split(',')
            try:
                lat, lon = float(c[la]), float(c[lo])
            except (ValueError, IndexError):
                continue
            if valid_pos(lat, lon) and (lat, lon) != (0.0, 0.0): return lat, lon
    except Exception:
        pass
    return None


# ---------- venues ----------
# Where people sail. A track is filed under the nearest venue within its radius; somewhere new gets an
# automatic venue ("New venue near 53.65, -3.01") that you name once.
DEFAULT_VENUES = [{'id': 'southport-sc', 'name': 'Southport SC (Marine Lake)', 'lat': 53.65827, 'lon': -3.001976, 'radius_m': 1500, 'auto': False}]


def load_venues():
    vs = read_json(VENUES, None)
    return vs if isinstance(vs, list) else [dict(v) for v in DEFAULT_VENUES]


def save_venues(vs):
    write_json(VENUES, vs)


def slug(name):
    return re.sub(r'-+', '-', re.sub(r'[^a-z0-9]+', '-', name.lower())).strip('-')[:30] or 'venue'


def auto_venue_id(lat, lon):
    return 'near-%s%s-%s%s' % (('%.2f' % abs(lat)).replace('.', ''), 'n' if lat >= 0 else 's', ('%.2f' % abs(lon)).replace('.', ''), 'e' if lon >= 0 else 'w')


def venue_for(pos):
    """Venue id for a position, adding an automatic venue if it's somewhere new. Call with `lock` held."""
    if not pos: return UNKNOWN_VENUE
    vs = load_venues()
    best = min(((trackstats._hav_m(pos[0], pos[1], v['lat'], v['lon']), v) for v in vs if 'lat' in v and 'lon' in v), default=None, key=lambda x: x[0])
    if best and best[0] <= best[1].get('radius_m', 1500): return best[1]['id']
    vid = auto_venue_id(*pos)
    if not any(v['id'] == vid for v in vs):
        vs.append({'id': vid, 'name': 'New venue near %.2f, %.2f' % pos, 'lat': round(pos[0], 4), 'lon': round(pos[1], 4), 'radius_m': 1500, 'auto': True})
        save_venues(vs)
    return vid


def venue_name(vid, vs=None):
    if vid == UNKNOWN_VENUE: return 'Unknown venue'
    return next((v['name'] for v in (vs or load_venues()) if v['id'] == vid), vid)


def venue_is_new(vid, vs):
    """Found automatically and not named yet (or no position at all)."""
    return vid == UNKNOWN_VENUE or any(v['id'] == vid and v.get('auto') for v in vs)


def migrate_date_folders():
    """Older docks filed sessions by date only ("2026-09-20"). Split each into date + venue folders."""
    moved = {}
    for day in sorted(os.listdir(SESSIONS)):
        src = os.path.join(SESSIONS, day)
        if not (os.path.isdir(src) and re.match(r'^\d{4}-\d{2}-\d{2}$', day)): continue
        groups = {}
        for f in session_tracks(src): groups.setdefault(venue_for(first_fix(os.path.join(src, f))), []).append(f)
        for vid, files in groups.items():
            dst = os.path.join(SESSIONS, f'{day}_{vid}'); os.makedirs(dst, exist_ok=True)
            for f in files:
                os.replace(os.path.join(src, f), os.path.join(dst, f)); moved[(day, f)] = f'{day}_{vid}'
            for j in ('races.json', 'meta.json', 'crew.json', 'owners.json'):   # the day's course and names go with every part
                if os.path.exists(os.path.join(src, j)) and not os.path.exists(os.path.join(dst, j)):
                    shutil.copyfile(os.path.join(src, j), os.path.join(dst, j))
        for f in os.listdir(src): os.remove(os.path.join(src, f))
        os.rmdir(src)
    return len(moved)


# ---------- pages ----------
@app.get('/')
def index():
    return send_from_directory(VIEWER, 'index.html')


@app.get('/favicon.ico')
def favicon():
    """The browser tab icon: a boat at the head of its wake, the same as the app icon."""
    resp = send_from_directory(VIEWER, 'favicon.svg', mimetype='image/svg+xml')
    resp.headers['Cache-Control'] = 'public, max-age=86400'
    return resp


@app.get('/viewer/<path:p>')
def viewer_static(p):
    return send_from_directory(VIEWER, p)


@app.get('/record')
def record_page():
    """Record a sail with the phone's own GPS in the browser, no app needed."""
    return send_from_directory(VIEWER, 'record.html')


@app.get('/admin')
def admin_page():
    if not accounts.ENABLED: return 'Accounts are off on this server (set WAKEBACK_ADMIN=<your email> to turn them on).', 404
    return send_from_directory(VIEWER, 'admin.html')


# ---------- sessions ----------
def visible_files(day, files, user, friends):
    """The tracks in a session folder this viewer may see, plus who owns them and how they're shared."""
    owners = owners_of(day)
    seen = [f for f in files if can_see(owners.get(f), user, friends)]
    me = (user or {}).get('email')
    share = {
        # names only: owners' emails stay on the server (the admin gets them, for the Tracks tab)
        'owners': {f: owners[f].get('name', '') for f in seen if f in owners},
        'sharing': {f: (owners[f].get('visibility') or 'friends') for f in seen if f in owners},
        'boats': {f: owners[f]['boat'] for f in seen if f in owners and owners[f].get('boat')},
        'mine': [f for f in seen if f not in owners or not owners[f].get('email') or owners[f].get('email', '').lower() == me] if accounts.ENABLED else seen,
    }
    if accounts.ENABLED and is_admin():
        share['owner_emails'] = {f: owners[f]['email'] for f in seen if f in owners and owners[f].get('email')}
    return seen, share


@app.get('/api/sessions')
@require_user
def sessions():
    out, vs = [], load_venues()
    user = current_user(); friends = friend_emails(user)
    for day, d, date, vid in iter_sessions():
        files, share = visible_files(day, session_tracks(d), user, friends)
        if not files: continue
        races = read_json(os.path.join(d, 'races.json'), [])
        out.append({'id': day, 'date': date, 'venue': vid, 'venue_name': venue_name(vid, vs), 'venue_new': venue_is_new(vid, vs),
                    'files': files, 'count': len(files), 'races': len(races) if isinstance(races, list) else 0, **share,
                    'stats': trackstats.session_stats(d, files)})
    out.sort(key=lambda s: (s['date'], s['venue_name']), reverse=True)
    return jsonify(out)


@app.get('/api/sessions/<day>/<name>')
@require_user
def track(day, name):
    if not SAFE.match(name): abort(400)
    d = session_dir(day)
    if not is_track(name) or not os.path.isfile(os.path.join(d, name)): abort(404)
    if not can_see(owners_of(day).get(name), current_user(), friend_emails(current_user())): abort(404)
    # A track is somebody's upload: it goes out as a plain download, never as a page. A ".gpx" full of script
    # opened in a browser tab must not run as part of this site (the viewer and the app only fetch the bytes).
    resp = send_from_directory(d, name, mimetype='application/octet-stream', as_attachment=True)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Content-Security-Policy'] = "sandbox; default-src 'none'"
    return resp


@app.post('/api/upload')
@require_user
def upload():
    """The app and the browser both post here. Field: file. Optional: puck (e.g. 'puck3'), owner_name,
    owner_email, visibility, boat."""
    f = request.files.get('file')
    if not f or not f.filename: return jsonify(error='no file'), 400
    # phones name files all sorts of ways ("Morning sail (2).GPX"): tidy rather than refuse
    name = re.sub(r'[^A-Za-z0-9._ -]+', '_', os.path.basename(f.filename)).strip(' ._') or 'track.gpx'
    if not is_track(name):
        return jsonify(error='That file isn\'t a GPX or CSV track. In your sailing app, look for "Export GPX".'), 400
    if len(name) > 100:
        base, ext = os.path.splitext(name); name = (base[:96].rstrip(' ._') or 'track') + ext
    # "puck" goes on the front of the file name, so it is only ever "puck3" (anything else is ignored: it used
    # to be taken as typed, and "../../viewer/x" put the file outside the sessions folder)
    puck = request.form.get('puck', '').strip()
    if not PUCK_FIELD_RE.match(puck): puck = ''
    owner_name = request.form.get('owner_name', '').strip()[:40]
    owner_email = request.form.get('owner_email', '').strip()[:120].lower()
    visibility = 'private' if request.form.get('visibility') == 'private' else 'friends'
    boat = request.form.get('boat', '').strip()[:40]   # which boat was sailed (Solo 5843, the Laser...)
    if puck and not name.lower().startswith(puck.lower()):
        name = f'{puck}_{name}'
    pk = puck_of(name)
    # a puck key signs the upload in as its owner, but only for the puck it was issued to
    key_row = getattr(g, 'puck_key', None)
    key_mismatch = bool(key_row and pk and key_row['puck'] != int(pk[4:]))
    if key_mismatch: app.logger.warning('Upload of %s with a key issued for puck%s: key ignored for ownership', name, key_row['puck'])
    elif key_row: accounts.touch_puck_key(request.headers.get('X-Puck-Key', ''))
    if accounts.ENABLED:
        u = current_user()
        if key_mismatch:
            owner_name, owner_email = '', ''
        # The track belongs to whoever's signed in. It can be filed as someone else's only when that someone is
        # an accepted friend (their puck, your phone) or you're the admin. Any other email, real or not, is
        # quietly ignored, so this can't be used to plant tracks on people or to find out who has an account.
        elif owner_email and owner_email != u['email'] and (is_admin() or owner_email in friend_emails(u)) \
                and owner_email in (known := accounts.users_by_email()):
            owner_name = known[owner_email]['name']
        else:
            owner_name, owner_email = u['name'], u['email']
    tmp = os.path.join(SESSIONS, f'.incoming_{uuid.uuid4().hex}{os.path.splitext(name)[1].lower()}')
    try:
        f.save(tmp)
        now = datetime.now(timezone.utc); when = first_timestamp(tmp) or now
        if not 2000 <= when.year <= 2100: when = now          # a nonsense date in the file: file it under today
        with lock:
            vid = venue_for(first_fix(tmp))
            day = f"{when.strftime('%Y-%m-%d')}_{vid}"
            dest_dir = os.path.join(SESSIONS, day)
            if not SESSION_RE.match(day) or not inside(dest_dir, SESSIONS): abort(400, 'That track can\'t be filed')
            os.makedirs(dest_dir, exist_ok=True)
            dest = os.path.join(dest_dir, name)
            base, ext = os.path.splitext(name); n = 1
            while os.path.exists(dest):
                n += 1; dest = os.path.join(dest_dir, f'{base}-{n}{ext}')
            # belt and braces: whatever the name is made of, the file lands in its session folder or nowhere
            if not inside(dest, dest_dir): abort(400, 'That file name can\'t be used')
            others = session_tracks(dest_dir)
            os.replace(tmp, dest)
            fname = os.path.basename(dest)
            # owner: whose puck/phone sent it (can edit/delete it later). Sailor: who was in the boat (crew).
            if owner_name:
                op = os.path.join(dest_dir, 'owners.json'); owners = read_json(op, {})
                if not isinstance(owners, dict): owners = {}
                owners[fname] = {'name': owner_name, **({'email': owner_email} if owner_email else {}), 'visibility': visibility, **({'boat': boat} if boat else {})}
                write_json(op, owners)
                # the owner's own track: name the boat after them unless someone's said otherwise (a name left
                # behind under this key with no track to go with it doesn't count)
                cp = os.path.join(dest_dir, 'crew.json'); crew = read_json(cp, {})
                if not isinstance(crew, dict): crew = {}
                if not crew.get(pk or fname) or not key_tracks(pk or fname, others): crew[pk or fname] = owner_name; write_json(cp, crew)
    finally:
        if os.path.exists(tmp): os.remove(tmp)
    if accounts.ENABLED: accounts.audit('upload', f'{day}/{fname}', {'owner': owner_email})
    return jsonify(ok=True, session=day, file=fname, venue=vid, venue_name=venue_name(vid))


@app.delete('/api/sessions/<day>/<name>')
@require_user
def delete_track(day, name):
    if not SAFE.match(name): abort(400)
    d = session_dir(day); p = os.path.join(d, name)
    if not is_track(name) or not os.path.isfile(p): abort(404)
    with lock:
        if not can_edit(owners_of(day).get(name)): return jsonify(error='Only the owner (or the admin) can remove this track'), 403
        os.remove(p)
        forget_track(d, name)
    if accounts.ENABLED: accounts.audit('delete_track', f'{day}/{name}')
    return jsonify(ok=True)


@app.post('/api/sessions/<day>/tracks/<name>')
@require_user
def track_settings(day, name):
    """Sharing (friends/private) and the boat — owner or admin. Admin may also hand a track to another user."""
    if not SAFE.match(name): abort(400)
    d = session_dir(day)
    if not is_track(name) or not os.path.isfile(os.path.join(d, name)): abort(404)
    b = request.get_json(silent=True) or {}
    op = os.path.join(d, 'owners.json')
    with lock:
        owners = read_json(op, {}); o = dict(owners.get(name) or {})
        if not can_edit(owners.get(name)): return jsonify(error='Only the owner (or the admin) can change this track'), 403
        changes = {}
        if b.get('visibility') in ('friends', 'private'): o['visibility'] = b['visibility']; changes['visibility'] = b['visibility']
        if 'boat' in b:
            boat = str(b.get('boat') or '').strip()[:40]
            if boat: o['boat'] = boat
            else: o.pop('boat', None)
            changes['boat'] = boat
        if 'owner_email' in b:
            if not is_admin(): return jsonify(error='Only the admin can change who owns a track'), 403
            email = str(b['owner_email'] or '').strip().lower()
            if email:
                known = accounts.users_by_email()
                if email not in known: return jsonify(error='No account with that email'), 400
                o['email'], o['name'] = email, known[email]['name']
            else:
                o.pop('email', None); o['name'] = str(b.get('owner_name') or o.get('name') or '')[:40]
            changes['owner'] = email or o.get('name')
        if not changes: return jsonify(error='nothing to change'), 400
        o.setdefault('visibility', 'friends'); o.setdefault('name', '')
        owners[name] = o; write_json(op, owners)
    if accounts.ENABLED: accounts.audit('track_settings', f'{day}/{name}', changes)
    return jsonify({'name': o.get('name', ''), 'visibility': o.get('visibility', 'friends'), 'boat': o.get('boat', ''), **({'email': o['email']} if is_admin() and o.get('email') else {})})


def disown_tracks(email):
    """An account was deleted by the admin: its tracks stay, as club tracks owned by name. Returns how many."""
    email = (email or '').lower(); n = 0
    with lock:
        for day, d, _, _ in iter_sessions():
            op = os.path.join(d, 'owners.json'); owners = read_json(op, {}); changed = False
            for o in (owners.values() if isinstance(owners, dict) else []):
                if isinstance(o, dict) and (o.get('email') or '').lower() == email:
                    o.pop('email'); changed = True; n += 1
            if changed: write_json(op, owners)
    return n
accounts.on_account_deleted = disown_tracks


def clean_marks(ms):
    """Course marks: name, position, and which side to leave them (port = red, stbd = green)."""
    out = []
    for m in (ms if isinstance(ms, list) else [])[:30]:
        try:
            lat, lon = float(m['lat']), float(m['lon'])
            if not valid_pos(lat, lon): continue
            out.append({'id': str(m.get('id', ''))[:16], 'name': str(m.get('name', 'Mark'))[:30], 'lat': lat, 'lon': lon,
                        'side': 'stbd' if m.get('side') == 'stbd' else 'port'})
        except (KeyError, TypeError, ValueError): pass
    return out


def clean_lines(ls):
    """Start/finish lines: kind, committee boat end (a) and pin end (b)."""
    out = []
    for l in (ls if isinstance(ls, list) else [])[:6]:
        try:
            ends = {}
            for w in ('a', 'b'):
                lat, lon = float(l[w]['lat']), float(l[w]['lon'])
                if not valid_pos(lat, lon): raise ValueError
                ends[w] = {'lat': lat, 'lon': lon}
            out.append({'id': str(l.get('id', ''))[:16], 'kind': l.get('kind') if l.get('kind') in ('start', 'finish', 'both') else 'start', **ends})
        except (KeyError, TypeError, ValueError): pass
    return out


def clean_weather(w):
    """Wind for the day from Open-Meteo: {src, lat, lon, got, pts: [[t_ms, dir, kn, gust|null], ...]}."""
    if not isinstance(w, dict): return None
    pts = []
    for p in (w.get('pts') if isinstance(w.get('pts'), list) else [])[:2000]:
        try:
            t, d, s = int(p[0]), float(p[1]) % 360, float(p[2])
            g_ = float(p[3]) if len(p) > 3 and p[3] is not None else None
            if math.isfinite(d) and 0 <= s <= 200 and (g_ is None or 0 <= g_ <= 250): pts.append([t, d, s, g_])
        except (TypeError, ValueError, IndexError, KeyError, OverflowError): pass
    if not pts: return None
    out = {'src': str(w.get('src', ''))[:40], 'pts': pts}
    try:
        lat, lon = float(w['lat']), float(w['lon'])
        if valid_pos(lat, lon): out['lat'], out['lon'] = lat, lon
    except (KeyError, TypeError, ValueError): pass
    try: out['got'] = int(w['got'])
    except (KeyError, TypeError, ValueError, OverflowError): pass
    return out


def clean_gun(v):
    try: return int(v) if v else None
    except (TypeError, ValueError, OverflowError): return None


# ---------- session meta: whole-session marks and your corrections to tacks/gybes/marks ----------
# A session's course, races and wind are for everyone with a track in it. Corrections ("fixes") and sailors'
# names are each about one track, and only go to (and are only changed by) the people who may see that track.
COURSE_PARTS = ('marks', 'lines', 'gun', 'weather')
NOT_YOURS = 'Someone else here set this up. You can add to it, but only they (or the admin) can change what they saved'


def _fix_key(f):
    return str(f.get('k', '')) if isinstance(f, dict) else ''


@app.get('/api/sessions/<day>/meta')
@require_user
def get_meta(day):
    v = session_access(day)
    got = read_json(os.path.join(v.d, 'meta.json'), {})
    if not isinstance(got, dict): got = {}
    if isinstance(got.get('fixes'), list): got['fixes'] = [f for f in got['fixes'] if v.sees(_fix_key(f))]
    return jsonify(got)


@app.put('/api/sessions/<day>/meta')
@require_user
def put_meta(day):
    v = session_access(day, edit=True)
    body = request.get_json(silent=True)
    if not isinstance(body, dict): return jsonify(error='expected an object'), 400
    fixes = []
    for f in (body.get('fixes') if isinstance(body.get('fixes'), list) else [])[:2000]:
        try:
            if f['kind'] in ('Tack', 'Gybe', 'Mark', 'none'): fixes.append({'k': str(f['k'])[:80], 't': int(f['t']), 'kind': f['kind']})
        except (KeyError, TypeError, ValueError, OverflowError): pass
    clean = {'marks': clean_marks(body.get('marks')), 'fixes': fixes, 'lines': clean_lines(body.get('lines'))}
    gun = clean_gun(body.get('gun'))
    if gun: clean['gun'] = gun
    wx = clean_weather(body.get('weather'))
    if wx: clean['weather'] = wx
    with lock:
        mp = os.path.join(v.d, 'meta.json'); cur = read_json(mp, {})
        if not isinstance(cur, dict): cur = {}
        if not v.all:
            # corrections to tracks they can't see were never sent to them: those stay exactly as they are
            hidden = [f for f in (cur.get('fixes') if isinstance(cur.get('fixes'), list) else []) if not v.sees(_fix_key(f))]
            clean['fixes'] = hidden + [f for f in clean['fixes'] if v.sees(f['k'])]
        differs = [k for k in COURSE_PARTS if (clean.get(k) or None) != (cur.get(k) or None)]
        if not all(v.course_is_theirs(k) for k in differs if cur.get(k)): return jsonify(error=NOT_YOURS), 403
        write_json(mp, clean)
        v.note_course(differs)
    return jsonify({**clean, 'fixes': [f for f in clean['fixes'] if v.sees(f['k'])]})


# ---------- races (time windows within a session day, each with its own marks) ----------
@app.get('/api/sessions/<day>/races')
@require_user
def get_races(day):
    v = session_access(day)
    got = read_json(os.path.join(v.d, 'races.json'), [])
    return jsonify(got if isinstance(got, list) else [])


@app.put('/api/sessions/<day>/races')
@require_user
def put_races(day):
    v = session_access(day, edit=True)
    body = request.get_json(silent=True)
    if not isinstance(body, list): return jsonify(error='expected a list'), 400
    clean = []
    for r in body[:100]:
        try:
            st, en = int(r['start']), int(r['end'])
            if en > st:
                race = {'name': str(r.get('name', 'Race'))[:40], 'start': st, 'end': en, 'marks': clean_marks(r.get('marks')), 'lines': clean_lines(r.get('lines'))}
                gun = clean_gun(r.get('gun'))
                if gun: race['gun'] = gun
                clean.append(race)
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError): pass
    clean.sort(key=lambda r: r['start'])
    with lock:
        rp = os.path.join(v.d, 'races.json'); cur = read_json(rp, [])
        if not isinstance(cur, list): cur = []
        # every race already saved is still there, untouched: this only adds, which anyone with a track here may do
        adds_only = all(r in clean for r in cur)
        if not adds_only and not v.course_is_theirs('races'): return jsonify(error=NOT_YOURS), 403
        write_json(rp, clean)
        if not cur or not adds_only: v.note_course(['races'] if clean != cur else [])     # adding to someone's races leaves them theirs
    return jsonify(clean)


# ---------- crew: who sailed which boat, per session ----------
# Kept under the track's file name, or "puck3" for a puck's files. You name the sailor for your own tracks.
def _crew(d):
    got = read_json(os.path.join(d, 'crew.json'), {})
    return got if isinstance(got, dict) else {}


@app.get('/api/sessions/<day>/crew')
@require_user
def get_crew(day):
    v = session_access(day)
    return jsonify({k: n for k, n in _crew(v.d).items() if v.sees(k)})


@app.put('/api/sessions/<day>/crew')
@require_user
def put_crew(day):
    v = session_access(day, edit=True)
    body = request.get_json(silent=True)
    if not isinstance(body, dict): return jsonify(error='expected an object'), 400
    clean = {str(k)[:80]: str(n).strip()[:40] for k, n in list(body.items())[:500] if str(n).strip()}
    with lock:
        if not v.all:
            # The app sends back every name it was given plus its own. Only the names for the caller's own tracks
            # are taken from it; everyone else's (seen or not) stay as they are, without complaint.
            cur = _crew(v.d)
            clean = {**{k: n for k, n in cur.items() if not v.edits(k)}, **{k: n for k, n in clean.items() if v.edits(k)}}
        write_json(os.path.join(v.d, 'crew.json'), clean)
    return jsonify({k: n for k, n in clean.items() if v.sees(k)})


# ---------- stats and the league ----------
def _rows_for(user, period, league=False):
    """Every visible track as a row with its owner, for stats and the league.
    For the league even the admin only sees what a friend would: private sails stay off the board."""
    since = trackstats.period_start(period)
    friends = friend_emails(user); vs = load_venues(); rows = []
    def on_board(o):
        if not (league and accounts.ENABLED and user and isinstance(o, dict)): return True
        email = (o.get('email') or '').lower()
        return not email or email == user['email'] or ((o.get('visibility') or 'friends') != 'private' and email in friends)
    for day, d, date, vid in iter_sessions():
        owners = owners_of(day)
        files = [f for f in session_tracks(d) if can_see(owners.get(f), user, friends) and on_board(owners.get(f))]
        if not files: continue
        st = trackstats.session_stats(d, files)
        for f in files:
            if f not in st or st[f]['start_ms'] < since: continue
            if not trackstats.counts(st[f]): continue         # too short to be a sail: not in stats or the league
            o = owners.get(f, {})
            rows.append({'session': day, 'date': date, 'venue': vid, 'venue_name': venue_name(vid, vs), 'file': f, 'stats': st[f],
                         'owner_email': (o.get('email') or '').lower(), 'owner_name': o.get('name') or '', 'boat': o.get('boat') or ''})
    return rows


def _names(values):
    """Distinct non-empty names, case-insensitively, first spelling kept, sorted."""
    seen = {}
    for v in values:
        if v and v.lower() not in seen: seen[v.lower()] = v
    return sorted(seen.values(), key=str.lower)


@app.get('/api/stats')
@require_user
def my_stats():
    """Your totals (or, without accounts, everything on this server): ?period=month|year|all"""
    user = current_user(); period = request.args.get('period', 'all')
    rows = _rows_for(user, period)
    if accounts.ENABLED and user:
        rows = [r for r in rows if r['owner_email'] == user['email'] or (not r['owner_email'] and r['owner_name'] == user['name'])]
    # ?boat=Solo 5843: just the sails in that boat. `boats` lists every boat you've sailed, for the picker.
    boats = _names(r['boat'] for r in rows)
    boat = request.args.get('boat', '').strip()
    if boat: rows = [r for r in rows if r['boat'].lower() == boat.lower()]
    return jsonify(period=period, boats=boats, boat=boat, **trackstats.summarise(rows))


@app.get('/api/league')
@require_user
def league():
    """You and your friends (and the club's unowned tracks), ranked: ?period=month|year|all"""
    user = current_user(); period = request.args.get('period', 'all')
    by = {}
    rows = _rows_for(user, period, league=True)
    # ?cls=Solo: only sails in that class of boat (the boat's name without its sail number)
    classes = _names(trackstats.boat_class(r['boat']) for r in rows)
    cls = request.args.get('cls', '').strip()
    if cls: rows = [r for r in rows if trackstats.boat_class(r['boat']).lower() == cls.lower()]
    for r in rows:
        key = r['owner_email'] or (r['owner_name'] or 'Club')
        by.setdefault(key, {'name': r['owner_name'] or 'Club', 'rows': []})['rows'].append(r)
    people = []
    for key, v in by.items():
        sm = trackstats.summarise(v['rows'])
        people.append({'name': v['name'], 'me': bool(user) and (key == user['email'] or (not '@' in key and key == user['name'])),
                       'sessions': sm['sessions'], 'dist_nm': sm['dist_nm'], 'moving_h': sm['moving_h'], 'max_kn': sm['max_kn'],
                       'avg_kn': sm['avg_kn'], 'best_avg_kn': sm['best_avg_kn'], 'longest_nm': sm.get('longest_nm', 0)})
    people.sort(key=lambda p: -p['dist_nm'])
    return jsonify(period=period, people=people, classes=classes, cls=cls)


# ---------- your data: take it with you, or take it away ----------
def _my_tracks(user):
    """(day, file, owner record) for every track this account owns."""
    out = []
    for day, d, _, _ in iter_sessions():
        owners = owners_of(day)
        for f in session_tracks(d):
            o = owners.get(f)
            if o and (o.get('email') or '').lower() == user['email']: out.append((day, f, o))
    return out


@app.get('/api/me/export')
@require_user
def export_me():
    """Everything held about you, as a zip: your account details, your friends' names, and your tracks."""
    if not accounts.ENABLED: abort(404)
    import io, zipfile
    from flask import send_file
    user = current_user(); vs = load_venues()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        listing = []
        for day, f, o in _my_tracks(user):
            m = SESSION_RE.match(day); vid = (m.group(2) if m else None) or UNKNOWN_VENUE
            z.write(os.path.join(SESSIONS, day, f), f'tracks/{day}/{f}')
            listing.append({'session': day, 'date': m.group(1) if m else day[:10], 'venue': venue_name(vid, vs), 'file': f,
                            'boat': o.get('boat') or '', 'sharing': o.get('visibility') or 'friends'})
        z.writestr('account.json', json.dumps({**accounts.export_account(user), 'tracks': listing}, indent=1))
        z.writestr('README.txt', 'Your WakeBack data.\n\naccount.json: your account details, friends and a list of your tracks.\n'
                                 'tracks/: every track you own, as recorded (CSV or GPX), by sailing day and venue.\n')
    accounts.audit('export', user['email'], {'tracks': len(listing)})
    buf.seek(0)
    return send_file(buf, mimetype='application/zip', as_attachment=True, download_name='wakeback-my-data.zip')


@app.delete('/api/me')
@require_user
def delete_me():
    """Delete your account and every track you own. Needs your password. Can't be undone."""
    if not accounts.ENABLED: abort(404)
    user = current_user()
    bad = accounts.check_can_delete(user, str((request.get_json(silent=True) or {}).get('password', '')))
    if bad: return bad
    n = 0
    with lock:
        for day, f, _ in _my_tracks(user):
            d = os.path.join(SESSIONS, day)
            try: os.remove(os.path.join(d, f))
            except OSError: continue
            n += 1
            forget_track(d, f)
            # nobody else's track left in the session: the course, names and stats go with it
            if not session_tracks(d): shutil.rmtree(d, ignore_errors=True)
    accounts.delete_account(user)
    accounts.audit('account_deleted', user['email'], {'tracks': n}, user={'id': None, 'email': user['email']})
    resp = jsonify(ok=True, tracks=n)
    resp.delete_cookie(accounts.COOKIE)
    return resp


@app.get('/api/sailors')
@require_user
def sailors():
    """Every name used in a session you can see, for the name picker."""
    names = set()
    for day, d, _, _ in iter_sessions():
        v = View(day)
        if not v.seen: continue
        names.update(str(n) for k, n in _crew(d).items() if n and v.sees(k))     # only from tracks you can see
    return jsonify(sorted(names, key=str.lower))


# ---------- venues ----------
# Who may do what, with accounts on: anyone adds a venue (it is theirs); anyone gives a name to one that was
# found automatically ("New venue near ...", which then becomes theirs); after that only whoever made or named
# it, or the admin, can change it. Only they can move it or change its size.
RADIUS_MAX, RADIUS_MAX_ADMIN = 5000, 20000          # metres: a lake or a bay, not a county
AUTO_ID_RE = re.compile(r'^near-(\d{1,5})([ns])-(\d{1,5})([ew])$')


def pub_venue(v):
    """A venue as sent out: without who made it (an email)."""
    return {k: x for k, x in v.items() if k != 'by'}


def looks_auto(vid, lat, lon):
    """Is this id the one an automatic venue at this position would have? (The app sends its own automatic
    venues up with auto: true; that is only believed for a venue that really is one.)"""
    m = AUTO_ID_RE.match(vid)
    if not m: return False
    la = int(m.group(1)) / 100 * (1 if m.group(2) == 'n' else -1); lo = int(m.group(3)) / 100 * (1 if m.group(4) == 'e' else -1)
    return abs(la - lat) <= 0.006 and abs(lo - lon) <= 0.006


@app.get('/api/venues')
@require_user
def venues():
    return jsonify(sorted((pub_venue(v) for v in load_venues()), key=lambda v: str(v.get('name', '')).lower()))


def clean_venue(b, old=None, place=True):
    """place: may they set where it is and how big, or only its name?"""
    v = dict(old or {})
    if 'name' in b:
        n = str(b['name']).strip()[:60]
        if not n: abort(400, 'a venue needs a name')
        v['name'] = n; v['auto'] = False
    top = RADIUS_MAX_ADMIN if not accounts.ENABLED or is_admin() else RADIUS_MAX
    for k, lo, hi in (('lat', -90, 90), ('lon', -180, 180), ('radius_m', 100, RADIUS_MAX_ADMIN)):
        if k in b and place:
            try: x = float(b[k])
            except (TypeError, ValueError): abort(400, f'bad {k}')
            if not lo <= x <= hi: abort(400, f'{k} out of range')        # (NaN fails this too)
            v[k] = round(x, 5) if k != 'radius_m' else int(min(x, top))   # too big is trimmed, not refused: the app's sync sends what it has
    return v


@app.post('/api/venues')
@require_user
def add_venue():
    b = request.get_json(silent=True)
    if not isinstance(b, dict) or not b.get('name') or 'lat' not in b or 'lon' not in b:
        return jsonify(error='name, lat and lon needed'), 400
    with lock:
        vs = load_venues()
        want = str(b.get('id') or '')
        if want and re.match(r'^[a-z0-9-]{1,40}$', want) and any(v['id'] == want for v in vs):
            return jsonify(pub_venue(next(v for v in vs if v['id'] == want)))      # already here (sync sends it again)
        vid = want if re.match(r'^[a-z0-9-]{1,40}$', want) else slug(str(b['name']))
        base, n = vid, 1
        while any(v['id'] == vid for v in vs) or vid == UNKNOWN_VENUE: n += 1; vid = f'{base}-{n}'
        v = clean_venue(b, {'id': vid, 'radius_m': 1500})
        # "automatic" (waiting for a name, which anyone may give it) is the server's to say, not the caller's
        v['auto'] = bool(b.get('auto', False)) and looks_auto(vid, v['lat'], v['lon'])
        if v['auto']: v['radius_m'] = 1500
        if accounts.ENABLED: v['by'] = current_user()['email']
        vs.append(v); save_venues(vs)
    return jsonify(pub_venue(v)), 201


@app.put('/api/venues/<vid>')
@require_user
def put_venue(vid):
    """Name a venue found automatically (anyone), or change one you made or named (you, or the admin)."""
    b = request.get_json(silent=True)
    if not isinstance(b, dict): return jsonify(error='expected an object'), 400
    with lock:
        vs = load_venues()
        i = next((k for k, v in enumerate(vs) if v['id'] == vid), None)
        if i is None: abort(404)
        me = current_user()['email'] if accounts.ENABLED else ''
        own = not accounts.ENABLED or is_admin() or (bool(vs[i].get('by')) and vs[i].get('by') == me)
        if not own and not vs[i].get('auto'):
            return jsonify(error='Only whoever added this venue (or the admin) can change it'), 403
        was_auto = bool(vs[i].get('auto'))
        vs[i] = clean_venue(b, vs[i], place=own)        # naming someone else's automatic venue: the name only
        if accounts.ENABLED and was_auto and not vs[i].get('auto') and not is_admin(): vs[i]['by'] = me    # named it: theirs to correct
        save_venues(vs)
    return jsonify(pub_venue(vs[i]))


@app.post('/api/sessions/<day>/move')
@require_user
def move_session(day):
    """Wrong venue? Move the whole session to another one (merging if that session exists)."""
    src = session_dir(day)
    b = request.get_json(silent=True) or {}
    vid = str(b.get('venue', ''))
    m = SESSION_RE.match(day)
    if not m: abort(404)
    if vid != UNKNOWN_VENUE and not any(v['id'] == vid for v in load_venues()): return jsonify(error='no such venue'), 400
    new = f'{m.group(1)}_{vid}'
    if new == day: return jsonify(session=day)
    with lock:
        owners = owners_of(day); tracks = session_tracks(src)
        # everyone's tracks move together, so everyone's (or the admin's) say-so is needed
        if not all(can_edit(owners.get(f)) for f in tracks): return jsonify(error='Only the owner of every track here (or the admin) can move this session'), 403
        dst = os.path.join(SESSIONS, new); os.makedirs(dst, exist_ok=True)
        dst_owners = read_json(os.path.join(dst, 'owners.json'), {}); src_crew = read_json(os.path.join(src, 'crew.json'), {})
        dst_crew = read_json(os.path.join(dst, 'crew.json'), {})
        renamed = {}
        for f in tracks:
            a, b2 = os.path.join(src, f), os.path.join(dst, f)
            base, ext = os.path.splitext(f); n = 1
            while os.path.exists(b2): n += 1; b2 = os.path.join(dst, f'{base}-{n}{ext}')
            os.replace(a, b2); renamed[f] = os.path.basename(b2)
            # a renamed file keeps its owner and sailor under the new name
            if f in owners: dst_owners[renamed[f]] = owners[f]
        for k, v in (src_crew.items() if isinstance(src_crew, dict) else []):
            if k in renamed: dst_crew[renamed[k]] = v
            else: dst_crew.setdefault(k, v)          # keyed by puck: the destination's name for that puck wins
        if dst_owners: write_json(os.path.join(dst, 'owners.json'), dst_owners)
        if dst_crew: write_json(os.path.join(dst, 'crew.json'), dst_crew)
        for f in os.listdir(src):
            a, b2 = os.path.join(src, f), os.path.join(dst, f)
            if f in ('crew.json', 'owners.json') or os.path.exists(b2): os.remove(a)
            else: os.replace(a, b2)
        os.rmdir(src)
    return jsonify(session=new)


# ---------- pucks ----------
# Pucks talk to their owner's phone over Bluetooth and never to this server, so there is no puck status here
# any more (no check-ins, no dock page, no WiFi settings). The list stays, empty, because the viewer and older
# builds of the app still ask for it. Puck keys (/api/pucks/keys, in accounts.py) are unchanged.
@app.get('/api/pucks')
@require_user
def pucks():
    return jsonify(pucks=[], now=int(time.time() * 1000))


# ---------- hello: the app checks it has found a WakeBack server ----------
@app.get('/api/hello')
def hello():
    return jsonify(dock='wakeback', time_ms=int(datetime.now(timezone.utc).timestamp() * 1000))


os.makedirs(SESSIONS, exist_ok=True)
_n = migrate_date_folders()
if _n: print(f'Moved {_n} track(s) from date-only folders into date + venue sessions')

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    print(f'WakeBack on http://localhost:{port}  (sessions in {SESSIONS})')
    app.run(host='0.0.0.0', port=port, debug=DEBUG)   # dev; the container runs gunicorn
