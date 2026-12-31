"""WakeBack accounts: users, sign-in, friends, sharing and the admin's tools.

Switched on by setting WAKEBACK_ADMIN=<your email> (the NAS). A laptop for development runs
without it: no logins, everything visible.

The admin account: set WAKEBACK_ADMIN_PASSWORD as well and it is made at start-up if it isn't there yet.
Without that, signing up with the admin email makes the admin only while the server has no accounts at
all (a brand new install). The compose file's placeholder (you@example.com) never makes an admin.

Storage: data/wakeback.db (SQLite) for users, sign-in tokens, friendships, settings and the audit
log. Who owns a track, and whether it's shared, stays in each session's owners.json
({"file": {"name", "email", "visibility": "friends"|"private"}}) so the phone app
and the server keep the same files.

API (all JSON):
  POST /api/auth/signup   {email, name, password}       -> {status: active|pending, token?}
  POST /api/auth/login    {email, password, cookie?}    -> {token, user}   (cookie: also set for the browser)
  POST /api/auth/logout
  POST /api/auth/forgot   {email}                       -> asks the admin for a reset code (always says ok)
  POST /api/auth/reset    {email, code, new}            -> sets a new password with the code the admin gave you
  GET  /api/admin/resets · POST /api/admin/resets/<id>/code -> {code} · DELETE /api/admin/resets/<id>
  GET  /api/me/export (a zip) · DELETE /api/me {password}   (in app.py: they touch the tracks)
  GET  /api/auth/me                                     -> {accounts: true, user, friends, pending_in, pending_out}
  GET  /api/friends                                     -> {friends: [...], incoming: [...], outgoing: [...]}
  POST /api/friends/request {email}  · POST /api/friends/<id>/accept · /decline · DELETE /api/friends/<id>
  POST /api/sessions/<session>/tracks/<file>  {visibility}   (owner or admin; admin may also set owner_email)
  GET  /api/admin/users · POST /api/admin/users/<id> {status,name,role,password}
  GET/PUT /api/admin/settings {auto_approve}
  GET  /api/admin/audit
  Puck keys: the app issues one per puck when it sets it up; an upload sent with it as X-Puck-Key is signed in
  as the key's owner (so their tracks are theirs).
  GET  /api/pucks/keys · POST /api/pucks/keys {puck, label?} -> {key, ...} · DELETE /api/pucks/keys/<id>
  GET  /api/admin/pucks · DELETE /api/admin/pucks/<id>   (revoke a lost or sold puck's key)
"""
import os, re, json, secrets, sqlite3, threading, time, hashlib, ipaddress
from contextlib import contextmanager
from functools import wraps
from flask import Blueprint, request, jsonify, g, abort, make_response
from werkzeug.security import generate_password_hash, check_password_hash

PLACEHOLDER_ADMINS = ('you@example.com',)      # what docker-compose.yml ships with: not an email anyone owns
_admin_env = os.environ.get('WAKEBACK_ADMIN', '').strip().lower()
ENABLED = bool(_admin_env)                     # accounts on (a placeholder still turns them on: never an open server by accident)
ADMIN_EMAIL = '' if _admin_env in PLACEHOLDER_ADMINS else _admin_env
TOKEN_DAYS = 365          # a sign-in not used for this long has run out (each use starts the clock again)
# Behind the Cloudflare tunnel the server only ever sees the tunnel's address, and the sailor's real one comes in
# a header. Headers are believed only when the connection itself comes from this machine or a private network
# (the tunnel, the NAS's Docker bridge): anyone else could type whatever they like in them. WAKEBACK_TRUST_PROXY=0
# never believes them (a server with its port open straight to the internet).
TRUST_PROXY = os.environ.get('WAKEBACK_TRUST_PROXY', 'private').strip().lower() not in ('0', 'off', 'no', 'false', 'never')
COOKIE = 'wb_token'
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')

bp = Blueprint('accounts', __name__)
_db_path = None
MIN_PW = 8
TOUCH_MS = 3600 * 1000     # a token's last_used is only written once an hour: the column is for tidying, not auditing
# app.py sets this: called with the email when the admin deletes an account, so its tracks become club tracks
on_account_deleted = None


def _pw_error(pw):
    """The reply for a password that's too short, or None when it's fine."""
    if len(str(pw or '')) < MIN_PW: return jsonify(error=f'Password needs at least {MIN_PW} characters'), 400
    return None


def init(data_dir):
    """Create the database. Call once at start-up (also fine when accounts are off: nothing else runs)."""
    global _db_path
    _db_path = os.path.join(data_dir, 'wakeback.db')
    os.makedirs(data_dir, exist_ok=True)
    with connect() as c:
        c.executescript('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL, pw TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user', status TEXT NOT NULL DEFAULT 'pending',
                created INTEGER NOT NULL, last_login INTEGER);
            CREATE TABLE IF NOT EXISTS tokens (
                hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created INTEGER NOT NULL, last_used INTEGER,
                device TEXT);
            CREATE TABLE IF NOT EXISTS friends (
                id INTEGER PRIMARY KEY, a INTEGER NOT NULL, b INTEGER NOT NULL, requested_by INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', created INTEGER NOT NULL, UNIQUE(a, b));
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS resets (
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL UNIQUE, requested INTEGER NOT NULL,
                code TEXT, expires INTEGER);
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, user_id INTEGER, who TEXT, action TEXT NOT NULL,
                target TEXT, details TEXT);
            CREATE TABLE IF NOT EXISTS pucks (
                id INTEGER PRIMARY KEY, hash TEXT UNIQUE NOT NULL, user_id INTEGER NOT NULL, puck INTEGER NOT NULL,
                label TEXT, created INTEGER NOT NULL, last_seen INTEGER, fw TEXT, revoked INTEGER);
        ''')


def apply_admin_reset():
    """The admin locked out with nobody to ask: set WAKEBACK_ADMIN_RESET=<new password> on the server and
    restart it once. The admin account's password becomes that; then take the setting out again."""
    pw = os.environ.get('WAKEBACK_ADMIN_RESET', '')
    if not (ADMIN_EMAIL and pw): return
    if len(pw) < MIN_PW:
        print(f'WAKEBACK_ADMIN_RESET ignored: the password needs at least {MIN_PW} characters'); return
    with transaction() as c:
        r = c.execute('SELECT id, pw FROM users WHERE email=?', (ADMIN_EMAIL,)).fetchone()
        n = 1 if r else 0
        if r and not check_password_hash(r['pw'], pw):     # left in place over a restart: nothing to do the second time
            c.execute('UPDATE users SET pw=?, status=\'active\' WHERE id=?', (generate_password_hash(pw), r['id']))
            c.execute('DELETE FROM tokens WHERE user_id=?', (r['id'],))     # whoever was signed in with the old one is out
        elif r:
            c.execute('UPDATE users SET status=\'active\' WHERE id=?', (r['id'],))
    print(f'WAKEBACK_ADMIN_RESET: password set for {ADMIN_EMAIL}. Now remove WAKEBACK_ADMIN_RESET and restart.' if n
          else f'WAKEBACK_ADMIN_RESET: no account for {ADMIN_EMAIL} yet; create it in the app.')


def ensure_admin():
    """Make the admin account at start-up from WAKEBACK_ADMIN + WAKEBACK_ADMIN_PASSWORD, if it isn't there yet.
    An admin account that already exists is left exactly as it is (its password too). If the email belongs to
    an ordinary account, whoever holds the server's settings is the admin: it becomes the admin's, with this
    password, and is signed out everywhere."""
    if ENABLED and not ADMIN_EMAIL:
        print('WAKEBACK_ADMIN is still the placeholder from docker-compose.yml: accounts are on but nobody is the admin. '
              'Set it to your own email (and WAKEBACK_ADMIN_PASSWORD) and restart.')
    pw = os.environ.get('WAKEBACK_ADMIN_PASSWORD', '')
    if not (ADMIN_EMAIL and pw): return
    if len(pw) < MIN_PW:
        print(f'WAKEBACK_ADMIN_PASSWORD ignored: the password needs at least {MIN_PW} characters'); return
    now = int(time.time() * 1000)
    with transaction() as c:
        r = c.execute('SELECT * FROM users WHERE email=?', (ADMIN_EMAIL,)).fetchone()
        if not r:
            c.execute('INSERT INTO users (email,name,pw,role,status,created) VALUES (?,?,?,?,?,?)',
                      (ADMIN_EMAIL, 'Admin', generate_password_hash(pw), 'admin', 'active', now))
            print(f'Admin account made for {ADMIN_EMAIL} (WAKEBACK_ADMIN_PASSWORD). Sign in and change the password.')
        elif r['role'] != 'admin':
            c.execute('UPDATE users SET role=\'admin\', status=\'active\', pw=? WHERE id=?', (generate_password_hash(pw), r['id']))
            c.execute('DELETE FROM tokens WHERE user_id=?', (r['id'],))
            print(f'{ADMIN_EMAIL} is now the admin, with the password from WAKEBACK_ADMIN_PASSWORD.')


@contextmanager
def transaction():
    """Several statements that happen together or not at all (deleting an account, resetting a password)."""
    with connect() as c:
        c.execute('BEGIN IMMEDIATE')
        try:
            yield c
        except BaseException:
            c.execute('ROLLBACK'); raise
        else:
            c.execute('COMMIT')


@contextmanager
def connect():
    """A connection that commits each statement and is closed afterwards."""
    c = sqlite3.connect(_db_path, timeout=10, isolation_level=None)   # autocommit
    try:
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA journal_mode=WAL')       # readers never block the one writer
        c.execute('PRAGMA busy_timeout=10000')
        yield c
    finally:
        c.close()


def setting(key, default=None):
    with connect() as c:
        r = c.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return json.loads(r['value']) if r else default


def set_setting(key, value):
    with connect() as c:
        c.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, json.dumps(value)))


def audit(action, target='', details=None, user=None):
    u = user if user is not None else getattr(g, 'user', None)
    with connect() as c:
        c.execute('INSERT INTO audit (ts,user_id,who,action,target,details) VALUES (?,?,?,?,?,?)',
                  (int(time.time() * 1000), u['id'] if u else None, u['email'] if u else None, action, target,
                   json.dumps(details) if details is not None else None))


def public_user(u):
    return {'id': u['id'], 'email': u['email'], 'name': u['name'], 'role': u['role'], 'status': u['status']}


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _token_from_request():
    """The sign-in token this request carries: a bearer header (the app) or the cookie (a browser)."""
    auth = request.headers.get('Authorization', '')
    return auth[7:].strip() if auth.lower().startswith('bearer ') else request.cookies.get(COOKIE, '')


def user_from_request():
    """The signed-in user for this request (bearer token or cookie), or None."""
    token = _token_from_request()
    if not token: return user_from_puck_key(request.headers.get('X-Puck-Key', ''))
    now = int(time.time() * 1000)
    with connect() as c:
        r = c.execute('SELECT u.*, t.last_used tlu, t.created tcr FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.hash=?', (_hash(token),)).fetchone()
        if not r: return None
        if now - (r['tlu'] or r['tcr'] or 0) > TOKEN_DAYS * 86400 * 1000:
            c.execute('DELETE FROM tokens WHERE hash=?', (_hash(token),))    # not used for a year: sign in again
            return None
        if not r['tlu'] or now - r['tlu'] > TOUCH_MS:
            c.execute('UPDATE tokens SET last_used=? WHERE hash=?', (now, _hash(token)))
    u = dict(r); u.pop('tlu', None); u.pop('tcr', None)
    return u if r['status'] == 'active' else None


# ---------------------------------------------------------------- puck keys

def user_from_puck_key(key):
    """The owner of a puck key (an upload sent with one), or None if there's no such live key.
    Leaves the key's row in g.puck_key so a route can check the key was issued for the puck in the request."""
    key = (key or '').strip()
    if not key: return None
    with connect() as c:
        r = c.execute('SELECT u.*, p.puck kpuck FROM pucks p JOIN users u ON u.id=p.user_id WHERE p.hash=? AND p.revoked IS NULL', (_hash(key),)).fetchone()
    if not (r and r['status'] == 'active'): return None
    g.puck_key = {'puck': r['kpuck']}
    u = dict(r); u.pop('kpuck', None)
    return u


def touch_puck_key(key):
    """An upload came in with this key: note when (shown with the key in the app and on /admin)."""
    key = (key or '').strip()
    if not key: return
    with connect() as c:
        c.execute('UPDATE pucks SET last_seen=? WHERE hash=? AND revoked IS NULL', (int(time.time() * 1000), _hash(key)))


def _puck_row(r, with_owner=False):
    out = {'id': r['id'], 'puck': r['puck'], 'label': r['label'] or '', 'created': r['created'], 'last_seen': r['last_seen'], 'fw': r['fw'],
           'revoked': r['revoked']}
    if with_owner: out['owner'] = {'id': r['user_id'], 'name': r['oname'], 'email': r['oemail']}
    return out


def current_user():
    if not hasattr(g, 'user'): g.user = user_from_request() if ENABLED else None
    return g.user


def require_user(f):
    @wraps(f)
    def w(*a, **k):
        if ENABLED and not current_user(): return jsonify(error='Please sign in', login=True), 401
        return f(*a, **k)
    return w


def require_account(f):
    """Routes that only mean something with accounts on (friends, passwords, puck keys): 404 otherwise."""
    @wraps(f)
    def w(*a, **k):
        if not ENABLED: return jsonify(error='Accounts are off on this server'), 404
        return f(*a, **k)
    return w


def require_admin(f):
    @wraps(f)
    def w(*a, **k):
        if not ENABLED: return jsonify(error='Accounts are off on this server'), 404
        u = current_user()
        if not u: return jsonify(error='Please sign in', login=True), 401
        if u['role'] != 'admin': return jsonify(error='Admin only'), 403
        return f(*a, **k)
    return w


def is_admin():
    u = current_user()
    return bool(u and u['role'] == 'admin')


def friend_emails(user):
    """Emails of everyone this user is friends with (accepted)."""
    if not user: return set()
    with connect() as c:
        rows = c.execute('''SELECT u.email FROM friends f JOIN users u ON u.id = CASE WHEN f.a=? THEN f.b ELSE f.a END
                            WHERE (f.a=? OR f.b=?) AND f.status='accepted' ''', (user['id'], user['id'], user['id'])).fetchall()
    return {r['email'] for r in rows}


def can_see(owner, user, friends):
    """May `user` see a track with this owners.json entry? (Accounts off: everything.)"""
    if not ENABLED: return True
    if not user: return False
    if user['role'] == 'admin': return True
    email = (owner or {}).get('email', '').lower() if isinstance(owner, dict) else ''
    if not email: return True                      # club tracks with no owner: everyone's
    if email == user['email']: return True
    return (owner.get('visibility') or 'friends') != 'private' and email in friends


def can_edit(owner):
    """May the signed-in user delete/change this track?"""
    if not ENABLED: return True
    u = current_user()
    if not u: return False
    if u['role'] == 'admin': return True
    email = (owner or {}).get('email', '').lower() if isinstance(owner, dict) else ''
    return email == u['email'] or not email         # your own, or an unowned club track


def _make_token(user_id, device):
    token = secrets.token_urlsafe(32)
    with connect() as c:
        c.execute('INSERT INTO tokens VALUES (?,?,?,?,?)', (_hash(token), user_id, int(time.time() * 1000), None, (device or '')[:80]))
        c.execute('UPDATE users SET last_login=? WHERE id=?', (int(time.time() * 1000), user_id))
    return token


def _reply_with_token(user, token, want_cookie):
    resp = make_response(jsonify(token=token, user=public_user(user), status=user['status']))
    if want_cookie:
        resp.set_cookie(COOKIE, token, max_age=TOKEN_DAYS * 86400, httponly=True, samesite='Lax', secure=is_https())
    return resp


# ---------------------------------------------------------------- brute-force brake
# Password guessing is slowed three ways, all by counting failures in the last ten minutes (in memory: gunicorn
# runs one worker):
#   per address            whoever is hammering, whichever account they try
#   per email + address    eight wrong tries at one account from one place and that place waits. Someone else's
#                          wrong guesses never lock you out of your own account from your own phone.
#   per email, everywhere  a much higher ceiling, for a guesser spread over many addresses
# From the third wrong try in a row the wait between tries doubles (1 s, 2 s, 4 s ... a minute). Nothing here
# sleeps: a refused try is answered at once with "wait", so guessing can't tie up the server's threads.
_attempts = {}            # key -> [t, ...] of failures in the window
_attempts_lock = threading.Lock()
RATE_WINDOW_S, RATE_PER_IP, RATE_PER_EMAIL, RATE_PER_EMAIL_ALL = 600, 20, 8, 200
DELAY_FREE, DELAY_MAX_S = 2, 60      # wrong tries before the growing wait starts; the longest wait
_DUMMY_PW = generate_password_hash(secrets.token_urlsafe(16))     # checked when there's no such account, so that takes as long


# this machine, and the home/Docker network ranges (10.x, 172.16-31.x, 192.168.x, and their IPv6 kin)
_LOCAL_NETS = [ipaddress.ip_network(n) for n in ('127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '::1/128', 'fc00::/7')]


def _peer_trusted():
    """Is the connection itself from this machine or a private network (the tunnel), so its headers can be believed?"""
    if not TRUST_PROXY: return False
    try: ip = ipaddress.ip_address(request.remote_addr or '')
    except ValueError: return False
    if getattr(ip, 'ipv4_mapped', None): ip = ip.ipv4_mapped
    return any(ip.version == n.version and ip in n for n in _LOCAL_NETS)


def client_ip():
    """The address the request really came from. An IPv6 address counts as its /64 (one household has billions)."""
    ip = request.remote_addr or '?'
    if _peer_trusted():
        fwd = (request.headers.get('CF-Connecting-IP') or request.headers.get('X-Forwarded-For', '').split(',')[-1]).strip()
        try: ip = str(ipaddress.ip_address(fwd))          # only ever a real address: this goes in the audit log
        except ValueError: pass
    try:
        a = ipaddress.ip_address(ip)
        if a.version == 6 and not a.ipv4_mapped: ip = str(ipaddress.ip_network(f'{a}/64', strict=False).network_address) + '/64'
    except ValueError: pass
    return ip


def is_https():
    """Did the sailor's browser use https? Behind the tunnel the server itself only sees plain http."""
    if request.is_secure: return True
    return _peer_trusted() and request.headers.get('X-Forwarded-Proto', '').split(',')[0].strip().lower() == 'https'


def _too_many(keys):
    """(True, seconds to wait) if any key is over its limit."""
    now = time.time()
    with _attempts_lock:
        for key, limit in keys:
            hits = [t for t in _attempts.get(key, []) if now - t < RATE_WINDOW_S]
            _attempts[key] = hits
            if len(hits) >= limit:
                return True, int(RATE_WINDOW_S - (now - hits[0])) + 1
            # the growing wait, for the email + address pair only
            if key.startswith('ea:') and len(hits) > DELAY_FREE:
                wait = min(DELAY_MAX_S, 2 ** (len(hits) - DELAY_FREE - 1)) - (now - hits[-1])
                if wait > 0: return True, int(wait) + 1
        # tidy the odd stale key so this never grows without bound
        if len(_attempts) > 5000:
            for k in [k for k, v in _attempts.items() if not v or now - v[-1] > RATE_WINDOW_S]: _attempts.pop(k, None)
    return False, 0


def _failed(keys):
    now = time.time()
    with _attempts_lock:
        for key, _ in keys:
            _attempts.setdefault(key, []).append(now)


def _cleared(email):
    """The right password, from here: this place's wrong tries at this account are forgotten, and the try just
    counted against the address is taken back."""
    ip = client_ip()
    with _attempts_lock:
        _attempts.pop(f'ea:{email}|{ip}', None)
        for k in ('ip:' + ip, 'e:' + email):
            if _attempts.get(k): _attempts[k].pop()


def _rate_keys(email):
    ip = client_ip()
    return [('ip:' + ip, RATE_PER_IP), (f'ea:{email}|{ip}', RATE_PER_EMAIL), ('e:' + email, RATE_PER_EMAIL_ALL)]


def _wait_text(wait):
    if wait < 90: return f'Too many tries. Wait {wait} second{"" if wait == 1 else "s"} and try again'
    return f'Too many tries. Wait {wait // 60} minutes and try again'


def _check_password_limited(email, pw, wrong=('Wrong email or password', 401)):
    """The user row if the password is right; a (json, status) reply otherwise — including 'slow down'."""
    email = email[:200]
    keys = _rate_keys(email)
    over, wait = _too_many(keys)
    if over:
        audit('login_blocked', email[:120], {'ip': client_ip()})
        return None, (jsonify(error=_wait_text(wait), wait_s=wait), 429)
    _failed(keys)       # counted before the (slow) password check, so a burst of guesses at once can't all get one
    with connect() as c:
        r = c.execute('SELECT * FROM users WHERE email=?', (email,)).fetchone()
    if not check_password_hash(r['pw'] if r else _DUMMY_PW, pw) or not r:
        return None, (jsonify(error=wrong[0]), wrong[1])
    _cleared(email)
    return dict(r), None


# ---------------------------------------------------------------- sign up / in / out

@bp.post('/api/auth/signup')
@require_account
def signup():
    b = request.get_json(silent=True) or {}
    email, name, pw = str(b.get('email', '')).strip().lower(), str(b.get('name', '')).strip()[:40], str(b.get('password', ''))
    if not EMAIL_RE.match(email): return jsonify(error='That doesn\'t look like an email address'), 400
    over, wait = _too_many([('signup:' + client_ip(), 5)])     # 5 sign-ups per address per 10 minutes
    if over: return jsonify(error='Too many sign-ups from here. Try again later'), 429
    _failed([('signup:' + client_ip(), 5)])
    if not name: return jsonify(error='What should we call you?'), 400
    bad = _pw_error(pw)
    if bad: return bad
    # Saying "already an account" does tell a stranger that email is registered. It stays: with no email service
    # there is no other way to tell someone who has forgotten they signed up, and sign-ups are limited per address.
    taken = (jsonify(error='There\'s already an account for that email. Log in instead.'), 409)
    auto = setting('auto_approve', False); pw_hash = generate_password_hash(pw)
    try:
        with transaction() as c:
            if c.execute('SELECT 1 FROM users WHERE email=?', (email,)).fetchone(): return taken
            # The admin email makes the admin by signing up only on a brand new server (no accounts at all). After
            # that it is an ordinary sign-up: the admin is made with WAKEBACK_ADMIN_PASSWORD, or by another admin.
            admin = bool(ADMIN_EMAIL) and email == ADMIN_EMAIL and not c.execute('SELECT 1 FROM users LIMIT 1').fetchone()
            status = 'active' if admin or auto else 'pending'
            cur = c.execute('INSERT INTO users (email,name,pw,role,status,created) VALUES (?,?,?,?,?,?)',
                            (email, name, pw_hash, 'admin' if admin else 'user', status, int(time.time() * 1000)))
            user = dict(c.execute('SELECT * FROM users WHERE id=?', (cur.lastrowid,)).fetchone())
    except sqlite3.IntegrityError:
        return taken                          # two sign-ups for one email at the same moment: the second is told as usual
    audit('signup', email, {'status': status}, user=user)
    if status != 'active':
        return jsonify(status='pending', user=public_user(user),
                       message='Account requested. You can log in once it\'s been approved.'), 202
    return _reply_with_token(user, _make_token(user['id'], b.get('device')), bool(b.get('cookie')))


@bp.post('/api/auth/login')
def login():
    b = request.get_json(silent=True) or {}
    email, pw = str(b.get('email', '')).strip().lower(), str(b.get('password', ''))
    user, bad = _check_password_limited(email, pw)
    if bad: return bad
    if user['status'] == 'pending': return jsonify(error='Your account hasn\'t been approved yet', status='pending'), 403
    if user['status'] == 'disabled': return jsonify(error='This account has been disabled', status='disabled'), 403
    audit('login', email, {'device': (b.get('device') or '')[:80]}, user=user)
    return _reply_with_token(user, _make_token(user['id'], b.get('device')), bool(b.get('cookie')))


@bp.post('/api/auth/logout')
def logout():
    token = _token_from_request()
    if token:
        with connect() as c: c.execute('DELETE FROM tokens WHERE hash=?', (_hash(token),))
    resp = make_response(jsonify(ok=True))
    resp.delete_cookie(COOKIE)
    return resp


@bp.get('/api/auth/me')
def me():
    if not ENABLED: return jsonify(accounts=False)
    u = current_user()
    if not u:
        # a pending user can ask how they're doing (email + password again)
        return jsonify(accounts=True, user=None, login=True), 401
    with connect() as c:
        n_in = c.execute("SELECT COUNT(*) n FROM friends WHERE status='pending' AND requested_by!=? AND (a=? OR b=?)", (u['id'], u['id'], u['id'])).fetchone()['n']
        n_out = c.execute("SELECT COUNT(*) n FROM friends WHERE status='pending' AND requested_by=?", (u['id'],)).fetchone()['n']
    return jsonify(accounts=True, user=public_user(u), friends=sorted(friend_emails(u)), pending_in=n_in, pending_out=n_out,
                   auto_approve=setting('auto_approve', False) if u['role'] == 'admin' else None)


@bp.post('/api/auth/status')
def status():
    """For the app's 'waiting for approval' screen: is this login active yet?"""
    b = request.get_json(silent=True) or {}
    user, bad = _check_password_limited(str(b.get('email', '')).strip().lower(), str(b.get('password', '')))
    if bad: return bad
    if user['status'] != 'active': return jsonify(status=user['status'])
    return _reply_with_token(user, _make_token(user['id'], b.get('device')), bool(b.get('cookie')))


@bp.post('/api/auth/password')
@require_account
@require_user
def change_password():
    b = request.get_json(silent=True) or {}
    u = current_user()
    _, bad = _check_password_limited(u['email'], str(b.get('old', '')), wrong=('Current password is wrong', 400))
    if bad: return bad
    bad = _pw_error(b.get('new'))
    if bad: return bad
    with transaction() as c:
        c.execute('UPDATE users SET pw=? WHERE id=?', (generate_password_hash(str(b['new'])), u['id']))
        # every other phone and browser signed in with the old password is signed out; this one stays in
        c.execute('DELETE FROM tokens WHERE user_id=? AND hash!=?', (u['id'], _hash(_token_from_request())))
    audit('password_changed', u['email'])
    return jsonify(ok=True)


# ---------------------------------------------------------------- forgot password
# No email service, so a reset goes through the admin: the sailor asks (their email only), the admin sees
# the request on /admin and makes a one-time code, passes it on however they like (WhatsApp, in person),
# and the sailor types it in with a new password. Codes last a day and work once.
CODE_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'      # no 0/O, 1/I/L
RESET_HOURS = 24


@bp.post('/api/auth/forgot')
@require_account
def forgot():
    email = str((request.get_json(silent=True) or {}).get('email', '')).strip().lower()
    if not EMAIL_RE.match(email): return jsonify(error='That doesn\'t look like an email address'), 400
    keys = [('forgot:' + client_ip(), 5)]
    over, _ = _too_many(keys)
    if over: return jsonify(error='Too many tries from here. Try again later'), 429
    _failed(keys)
    with connect() as c:
        u = c.execute('SELECT * FROM users WHERE email=?', (email,)).fetchone()
        if u and u['status'] != 'disabled':
            c.execute('INSERT INTO resets (user_id, requested) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET requested=excluded.requested',
                      (u['id'], int(time.time() * 1000)))
    if u: audit('password_forgot', email, user=dict(u))
    # the same answer whether or not there's an account, so this can't be used to find out who has one
    return jsonify(ok=True, message='If there\'s an account for that email, the admin has been asked for a reset code.')


@bp.post('/api/auth/reset')
@require_account
def reset_password():
    b = request.get_json(silent=True) or {}
    email, new = str(b.get('email', '')).strip().lower()[:200], str(b.get('new', ''))
    code = ''.join(ch for ch in str(b.get('code', '')).upper() if ch.isalnum())
    keys = _rate_keys(email)
    over, wait = _too_many(keys)
    if over: return jsonify(error=_wait_text(wait), wait_s=wait), 429
    bad = _pw_error(new)
    if bad: return bad
    pw_hash = generate_password_hash(new)
    with transaction() as c:      # the new password, signing out and using up the code: all or nothing
        r = c.execute('SELECT r.*, u.email FROM resets r JOIN users u ON u.id=r.user_id WHERE u.email=?', (email,)).fetchone()
        ok = bool(r and r['code'] and code and r['expires'] and r['expires'] > time.time() * 1000 and secrets.compare_digest(r['code'], _hash(code)))
        if not ok:
            _failed(keys)
            return jsonify(error='That code isn\'t right, or it has run out. Ask the admin for a new one.'), 400
        c.execute('UPDATE users SET pw=? WHERE id=?', (pw_hash, r['user_id']))
        c.execute('DELETE FROM tokens WHERE user_id=?', (r['user_id'],))     # signed out everywhere: sign in again with the new one
        c.execute('DELETE FROM resets WHERE id=?', (r['id'],))
        user = dict(c.execute('SELECT * FROM users WHERE id=?', (r['user_id'],)).fetchone())
    _cleared(email)
    audit('password_reset', email, user=user)
    return jsonify(ok=True)


@bp.get('/api/admin/resets')
@require_admin
def admin_resets():
    with connect() as c:
        rows = c.execute('SELECT r.*, u.email, u.name FROM resets r JOIN users u ON u.id=r.user_id ORDER BY r.requested DESC').fetchall()
    now = time.time() * 1000
    return jsonify(resets=[{'id': r['id'], 'email': r['email'], 'name': r['name'], 'requested': r['requested'],
                            'has_code': bool(r['code'] and r['expires'] and r['expires'] > now), 'expires': r['expires']} for r in rows])


@bp.post('/api/admin/resets/<int:rid>/code')
@require_admin
def admin_reset_code(rid):
    code = ''.join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    with connect() as c:
        r = c.execute('SELECT r.*, u.email, u.name FROM resets r JOIN users u ON u.id=r.user_id WHERE r.id=?', (rid,)).fetchone()
        if not r: abort(404)
        c.execute('UPDATE resets SET code=?, expires=? WHERE id=?', (_hash(code), int((time.time() + RESET_HOURS * 3600) * 1000), rid))
    audit('reset_code_made', r['email'])
    # shown once, to pass on to them; only its hash is kept
    return jsonify(code=f'{code[:4]}-{code[4:]}', email=r['email'], name=r['name'], hours=RESET_HOURS)


@bp.delete('/api/admin/resets/<int:rid>')
@require_admin
def admin_reset_dismiss(rid):
    with connect() as c:
        n = c.execute('DELETE FROM resets WHERE id=?', (rid,)).rowcount
    if not n: abort(404)
    return jsonify(ok=True)


# ---------------------------------------------------------------- your data (used by app.py's /api/me routes)

def export_account(user):
    """What's held about this person, apart from their tracks."""
    with connect() as c:
        u = c.execute('SELECT * FROM users WHERE id=?', (user['id'],)).fetchone()
        pucks = [r['puck'] for r in c.execute('SELECT puck FROM pucks WHERE user_id=? AND revoked IS NULL ORDER BY puck', (user['id'],))]
    fr = _friends_of(user['id'])
    return {'name': u['name'], 'email': u['email'], 'role': u['role'], 'created_ms': u['created'], 'last_login_ms': u['last_login'],
            'friends': [f['user']['name'] for f in fr['friends']],
            'friend_requests_waiting': len(fr['incoming']) + len(fr['outgoing']),
            'pucks': pucks}


def check_can_delete(user, password):
    """None if this account may be deleted with this password, else the (json, status) reply."""
    if user['role'] == 'admin':
        return jsonify(error='The admin account can\'t be deleted from the app: it runs the server. Make someone else admin first.'), 400
    _, bad = _check_password_limited(user['email'], password, wrong=('That password is wrong', 400))
    return bad


def delete_account(user):
    with transaction() as c:      # the account and everything hanging off it go together
        for q in ('DELETE FROM tokens WHERE user_id=?', 'DELETE FROM resets WHERE user_id=?'):
            c.execute(q, (user['id'],))
        c.execute('DELETE FROM friends WHERE a=? OR b=?', (user['id'], user['id']))
        c.execute('DELETE FROM pucks WHERE user_id=?', (user['id'],))
        c.execute('DELETE FROM users WHERE id=?', (user['id'],))


# ---------------------------------------------------------------- friends

def _friend_row(r, me_id):
    other = {'id': r['oid'], 'name': r['oname'], 'email': r['oemail']}
    return {'id': r['id'], 'status': r['status'], 'requested_by_me': r['requested_by'] == me_id, 'user': other, 'created': r['created']}


def _friends_of(me_id):
    with connect() as c:
        rows = c.execute('''SELECT f.*, u.id oid, u.name oname, u.email oemail FROM friends f
                            JOIN users u ON u.id = CASE WHEN f.a=? THEN f.b ELSE f.a END
                            WHERE f.a=? OR f.b=? ORDER BY u.name COLLATE NOCASE''', (me_id, me_id, me_id)).fetchall()
    out = {'friends': [], 'incoming': [], 'outgoing': []}
    for r in rows:
        fr = _friend_row(r, me_id)
        out['friends' if r['status'] == 'accepted' else ('outgoing' if r['requested_by'] == me_id else 'incoming')].append(fr)
    return out


@bp.get('/api/friends')
@require_account
@require_user
def friends():
    return jsonify(_friends_of(current_user()['id']))


@bp.post('/api/friends/request')
@require_account
@require_user
def friend_request():
    me_ = current_user()
    email = str((request.get_json(silent=True) or {}).get('email', '')).strip().lower()
    if email == me_['email']: return jsonify(error='That\'s you'), 400
    with connect() as c:
        other = c.execute("SELECT * FROM users WHERE email=? AND status='active'", (email,)).fetchone()
        if not other: return jsonify(error='No WakeBack account with that email yet. Ask them to create one in the app first.'), 404
        a, b = sorted((me_['id'], other['id']))
        ex = c.execute('SELECT * FROM friends WHERE a=? AND b=?', (a, b)).fetchone()
        if ex:
            if ex['status'] == 'accepted': return jsonify(error=f"You're already friends with {other['name']}"), 409
            if ex['requested_by'] != me_['id']:   # they asked first: this counts as accepting
                c.execute("UPDATE friends SET status='accepted' WHERE id=?", (ex['id'],))
                accepted = True
            else:
                return jsonify(ok=True, status='pending', name=other['name'], message='Already asked; waiting for them')
        else:
            accepted = False
            try:
                c.execute('INSERT INTO friends (a,b,requested_by,status,created) VALUES (?,?,?,?,?)', (a, b, me_['id'], 'pending', int(time.time() * 1000)))
            except sqlite3.IntegrityError:    # asked twice at the same moment (or they asked just now): it's there
                return jsonify(ok=True, status='pending', name=other['name'], message='Already asked; waiting for them')
    audit('friend_accept' if accepted else 'friend_request', other['email'])
    return jsonify(ok=True, status='accepted' if accepted else 'pending', name=other['name'])


@bp.post('/api/friends/<int:fid>/<action>')
@require_account
@require_user
def friend_action(fid, action):
    me_ = current_user()
    if action not in ('accept', 'decline'): abort(404)
    with connect() as c:
        r = c.execute('SELECT * FROM friends WHERE id=? AND (a=? OR b=?)', (fid, me_['id'], me_['id'])).fetchone()
        if not r: abort(404)
        if action == 'accept':
            if r['requested_by'] == me_['id']: return jsonify(error='Waiting for them to accept'), 400
            c.execute("UPDATE friends SET status='accepted' WHERE id=?", (fid,))
        else:
            c.execute('DELETE FROM friends WHERE id=?', (fid,))
    audit('friend_' + action, str(fid))
    return jsonify(ok=True)


@bp.delete('/api/friends/<int:fid>')
@require_account
@require_user
def unfriend(fid):
    me_ = current_user()
    with connect() as c:
        n = c.execute('DELETE FROM friends WHERE id=? AND (a=? OR b=?)', (fid, me_['id'], me_['id'])).rowcount
    if not n: abort(404)
    audit('unfriend', str(fid))
    return jsonify(ok=True)


# ---------------------------------------------------------------- admin

@bp.get('/api/admin/users')
@require_admin
def admin_users():
    with connect() as c:
        rows = c.execute('SELECT * FROM users ORDER BY status DESC, name COLLATE NOCASE').fetchall()
        friends_n = {r['id']: r['n'] for r in c.execute("SELECT u.id, COUNT(f.id) n FROM users u LEFT JOIN friends f ON f.status='accepted' AND (f.a=u.id OR f.b=u.id) GROUP BY u.id")}
    return jsonify(users=[{**public_user(r), 'created': r['created'], 'last_login': r['last_login'], 'friends': friends_n.get(r['id'], 0)} for r in rows],
                   auto_approve=setting('auto_approve', False), admin_email=ADMIN_EMAIL)


@bp.post('/api/admin/users/<int:uid>')
@require_admin
def admin_user(uid):
    b = request.get_json(silent=True) or {}
    me_ = current_user()
    if b.get('password'):
        bad = _pw_error(b['password'])
        if bad: return bad
    with transaction() as c:      # a new password and signing them out happen together
        r = c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
        if not r: abort(404)
        changes = {}
        if b.get('status') in ('active', 'pending', 'disabled'):
            if uid == me_['id'] and b['status'] != 'active': return jsonify(error='You can\'t lock yourself out'), 400
            c.execute('UPDATE users SET status=? WHERE id=?', (b['status'], uid)); changes['status'] = b['status']
            if b['status'] == 'disabled': c.execute('DELETE FROM tokens WHERE user_id=?', (uid,))
        if b.get('role') in ('admin', 'user'):
            if uid == me_['id'] and b['role'] != 'admin': return jsonify(error='You can\'t demote yourself'), 400
            c.execute('UPDATE users SET role=? WHERE id=?', (b['role'], uid)); changes['role'] = b['role']
        if str(b.get('name', '')).strip():
            c.execute('UPDATE users SET name=? WHERE id=?', (str(b['name']).strip()[:40], uid)); changes['name'] = str(b['name']).strip()[:40]
        if b.get('password'):
            c.execute('UPDATE users SET pw=? WHERE id=?', (generate_password_hash(str(b['password'])), uid))
            # signed out everywhere (the admin changing their own stays signed in here)
            c.execute('DELETE FROM tokens WHERE user_id=? AND hash!=?', (uid, _hash(_token_from_request()) if uid == me_['id'] else ''))
            changes['password'] = 'reset'
        if b.get('sign_out'):
            c.execute('DELETE FROM tokens WHERE user_id=?', (uid,)); changes['sign_out'] = True
        user = dict(c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone())
    audit('admin_user', user['email'], changes)
    return jsonify(public_user(user))


@bp.delete('/api/admin/users/<int:uid>')
@require_admin
def admin_delete_user(uid):
    """The account goes; its tracks stay as club tracks owned by name (the email is taken off them)."""
    if uid == current_user()['id']: return jsonify(error='You can\'t delete yourself'), 400
    with connect() as c:
        r = c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if not r: abort(404)
    delete_account(dict(r))
    n = on_account_deleted(r['email']) if on_account_deleted else 0
    audit('admin_delete_user', r['email'], {'tracks_kept': n})
    return jsonify(ok=True, tracks_kept=n)


@bp.get('/api/admin/settings')
@require_admin
def admin_settings():
    return jsonify(auto_approve=setting('auto_approve', False))


@bp.put('/api/admin/settings')
@require_admin
def admin_put_settings():
    b = request.get_json(silent=True) or {}
    if 'auto_approve' in b:
        set_setting('auto_approve', bool(b['auto_approve']))
        audit('setting', 'auto_approve', bool(b['auto_approve']))
    return jsonify(auto_approve=setting('auto_approve', False))


@bp.get('/api/admin/audit')
@require_admin
def admin_audit():
    with connect() as c:
        rows = c.execute('SELECT * FROM audit ORDER BY id DESC LIMIT 300').fetchall()
    return jsonify([{**dict(r), 'details': json.loads(r['details']) if r['details'] else None} for r in rows])


# ---------------------------------------------------------------- puck key routes (helpers above, by user_from_request)

@bp.get('/api/pucks/keys')
@require_account
@require_user
def my_puck_keys():
    with connect() as c:
        rows = c.execute('SELECT * FROM pucks WHERE user_id=? AND revoked IS NULL ORDER BY puck', (current_user()['id'],)).fetchall()
    return jsonify(pucks=[_puck_row(r) for r in rows])


@bp.post('/api/pucks/keys')
@require_account
@require_user
def issue_puck_key():
    """A new key for puck N, tied to you. Any earlier key you had for that number is revoked (one phone sets
    a puck up at a time), so setting a puck up again just works. The key is only ever shown here, once."""
    b = request.get_json(silent=True) or {}
    try: puck = int(str(b.get('puck', '')).replace('puck', ''))
    except ValueError: return jsonify(error='Puck number missing'), 400
    if not 1 <= puck <= 99: return jsonify(error='Puck number must be 1 to 99'), 400
    label = str(b.get('label', '')).strip()[:40]
    u = current_user(); key = secrets.token_urlsafe(24); now = int(time.time() * 1000)
    with connect() as c:
        c.execute('UPDATE pucks SET revoked=? WHERE user_id=? AND puck=? AND revoked IS NULL', (now, u['id'], puck))
        c.execute('INSERT INTO pucks (hash,user_id,puck,label,created) VALUES (?,?,?,?,?)', (_hash(key), u['id'], puck, label, now))
        r = c.execute('SELECT * FROM pucks WHERE hash=?', (_hash(key),)).fetchone()
    audit('puck_key', f'puck{puck}', {'label': label} if label else None)
    return jsonify(key=key, **_puck_row(r))


@bp.delete('/api/pucks/keys/<int:pid>')
@require_account
@require_user
def revoke_my_puck_key(pid):
    with connect() as c:
        r = c.execute('SELECT * FROM pucks WHERE id=? AND user_id=?', (pid, current_user()['id'])).fetchone()
        if not r: abort(404)
        c.execute('UPDATE pucks SET revoked=? WHERE id=? AND revoked IS NULL', (int(time.time() * 1000), pid))
    audit('puck_revoke', f'puck{r["puck"]}')
    return jsonify(ok=True)


@bp.get('/api/admin/pucks')
@require_admin
def admin_pucks():
    with connect() as c:
        rows = c.execute('''SELECT p.*, u.name oname, u.email oemail FROM pucks p JOIN users u ON u.id=p.user_id
                            ORDER BY p.revoked IS NOT NULL, p.puck, p.created DESC''').fetchall()
    return jsonify(pucks=[_puck_row(r, with_owner=True) for r in rows])


@bp.delete('/api/admin/pucks/<int:pid>')
@require_admin
def admin_revoke_puck(pid):
    with connect() as c:
        r = c.execute('SELECT p.*, u.email oemail FROM pucks p JOIN users u ON u.id=p.user_id WHERE p.id=?', (pid,)).fetchone()
        if not r: abort(404)
        c.execute('UPDATE pucks SET revoked=? WHERE id=? AND revoked IS NULL', (int(time.time() * 1000), pid))
    audit('admin_puck_revoke', f'puck{r["puck"]}', {'owner': r['oemail']})
    return jsonify(ok=True)


def users_by_email():
    with connect() as c:
        return {r['email']: public_user(r) for r in c.execute('SELECT * FROM users')}
