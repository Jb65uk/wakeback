#!/usr/bin/env python3
"""Checks the server's account routes end to end, on a throwaway copy:  python tools/test_server.py
Covers: tiny tracks left out of stats, stats by boat, league by class, forgot password, puck keys, who may read and change
a session, moving sessions, venues, the admin deleting a user, export, delete account.
And the things a stranger might try: file names that climb out of the sessions folder, the old dock routes,
broken track files, reading or wiping other people's names and races, planting tracks on other accounts, old
sign-ins, locking someone out with wrong passwords, numbers that aren't numbers."""
import glob, io, json, math, os, shutil, sqlite3, sys, tempfile, time as real_time, zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
tmp = tempfile.mkdtemp(prefix='wakeback_test_')
shutil.copytree(os.path.join(ROOT, 'server'), os.path.join(tmp, 'server'))
shutil.copytree(os.path.join(ROOT, 'viewer'), os.path.join(tmp, 'viewer'))
os.environ['WAKEBACK_ADMIN'] = 'admin@example.com'
for k in ('WAKEBACK_ADMIN_RESET', 'WAKEBACK_ADMIN_PASSWORD', 'WAKEBACK_TRUST_PROXY'): os.environ.pop(k, None)
sys.path.insert(0, os.path.join(tmp, 'server'))
import app as wb, accounts        # noqa: E402



@wb.app.get('/api/_boom')
def _boom():
    raise RuntimeError('on purpose')   # a bug in a route: the app must still get JSON back


c = wb.app.test_client()
T0 = 1790000000000                # a fixed morning, ms


def track(minutes, kn=4.0, t0=T0, lat0=53.6503):
    """A straight sail north at `kn` for `minutes`, one fix a second, in the puck's CSV."""
    rows = ['t_ms,lat,lon,sog_kn']
    for s in range(int(minutes * 60) + 1):
        rows.append(f'{t0 + s * 1000},{lat0 + s * kn / 1.943844 / 111320:.7f},-3.0102,{kn}')
    return '\n'.join(rows).encode()


def signup(email, name, pw='password1'):
    r = c.post('/api/auth/signup', json={'email': email, 'name': name, 'password': pw})
    assert r.status_code in (200, 202), r.get_json()
    return r.get_json().get('token')


def H(tok): return {'Authorization': f'Bearer {tok}'}


def upload(tok, name, data, boat='', **form):
    r = c.post('/api/upload', headers=H(tok), data={'file': (io.BytesIO(data), name), 'boat': boat, **form}, content_type='multipart/form-data')
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def owners_json(day, what='owners'):
    try:
        with open(os.path.join(tmp, 'data', 'sessions', day, f'{what}.json')) as f: return json.load(f)
    except FileNotFoundError: return {}


def login(email, pw, **kw):
    return c.post('/api/auth/login', json={'email': email, 'password': pw}, **kw)


def FROM(ip): return {'environ_base': {'REMOTE_ADDR': ip}}      # a request that comes straight from this address


class Clock:
    """The accounts module's clock, so the test can let ten minutes pass in no time."""
    skew = 0
    def time(self): return real_time.time() + self.skew
clock = Clock(); accounts.time = clock


def db(sql, *args):
    con = sqlite3.connect(os.path.join(tmp, 'data', 'wakeback.db')); con.execute(sql, args); con.commit(); con.close()


try:
    admin = signup('admin@example.com', 'Admin')
    assert admin, 'the admin account is active straight away'
    c.put('/api/admin/settings', headers=H(admin), json={'auto_approve': True})
    james = signup('james@example.com', 'James')
    dave = signup('dave@example.com', 'Dave')
    c.delete_cookie('wb_token')

    # ---- tiny tracks: saved and replayable, but not in stats or the league
    upload(james, 'solo_am.csv', track(30, 4.0), boat='Solo 5843')
    upload(james, 'test_2min.csv', track(2, 3.0, t0=T0 + 4 * 3600_000), boat='Solo 5843')
    upload(james, 'mirror_pm.csv', track(20, 3.0, t0=T0 + 6 * 3600_000), boat='Mirror 70012')
    sess = c.get('/api/sessions', headers=H(james)).get_json()
    assert sum(len(s['files']) for s in sess) == 3, 'all three tracks are still there to replay'
    st = c.get('/api/stats', headers=H(james)).get_json()
    assert st['tracks'] == 2, st
    assert st['longest_track']['file'] == 'solo_am.csv'

    # ---- stats by boat
    assert st['boats'] == ['Mirror 70012', 'Solo 5843'], st['boats']
    solo = c.get('/api/stats?boat=solo 5843', headers=H(james)).get_json()
    assert solo['tracks'] == 1 and solo['boats'] == st['boats'] and abs(solo['dist_nm'] - 2.0) < 0.1, solo
    assert c.get('/api/stats?boat=Laser', headers=H(james)).get_json()['tracks'] == 0

    # ---- league by class: Dave's Solo counts with James's, by class not sail number
    upload(dave, 'dave.csv', track(40, 4.5, t0=T0 + 600_000), boat='Solo 5501')
    c.post('/api/friends/request', headers=H(james), json={'email': 'dave@example.com'})
    c.post('/api/friends/request', headers=H(dave), json={'email': 'james@example.com'})     # asking back = accepting
    lg = c.get('/api/league', headers=H(james)).get_json()
    assert lg['classes'] == ['Mirror', 'Solo'], lg['classes']
    assert {p['name'] for p in lg['people']} == {'James', 'Dave'}
    solos = c.get('/api/league?cls=Solo', headers=H(james)).get_json()['people']
    assert [p['name'] for p in solos] == ['Dave', 'James'] and abs(solos[1]['dist_nm'] - 2.0) < 0.1, solos
    mirrors = c.get('/api/league?cls=mirror', headers=H(james)).get_json()['people']
    assert [p['name'] for p in mirrors] == ['James']

    # ---- forgot password: ask, admin makes a code, the code works once
    assert c.post('/api/auth/forgot', json={'email': 'nobody@example.com'}).get_json()['ok'], 'no hint whether an account exists'
    assert c.post('/api/auth/forgot', json={'email': 'james@example.com'}).status_code == 200
    reqs = c.get('/api/admin/resets', headers=H(admin)).get_json()['resets']
    assert [r['email'] for r in reqs] == ['james@example.com'] and not reqs[0]['has_code']
    assert c.get('/api/admin/resets', headers=H(james)).status_code == 403
    r = c.post('/api/auth/reset', json={'email': 'james@example.com', 'code': 'AAAA-AAAA', 'new': 'newpassword'})
    assert r.status_code == 400, 'no code made yet'
    code = c.post(f"/api/admin/resets/{reqs[0]['id']}/code", headers=H(admin)).get_json()['code']
    assert len(code) == 9 and code[4] == '-'
    assert c.post('/api/auth/reset', json={'email': 'james@example.com', 'code': 'ZZZZ-ZZZZ', 'new': 'newpassword'}).status_code == 400
    assert c.post('/api/auth/reset', json={'email': 'james@example.com', 'code': code, 'new': 'short'}).status_code == 400
    assert c.post('/api/auth/reset', json={'email': 'james@example.com', 'code': code.lower().replace('-', ' '), 'new': 'newpassword'}).status_code == 200
    assert c.get('/api/stats', headers=H(james)).status_code == 401, 'old sign-ins are ended'
    assert c.post('/api/auth/reset', json={'email': 'james@example.com', 'code': code, 'new': 'another1234'}).status_code == 400, 'a code works once'
    assert c.post('/api/auth/login', json={'email': 'james@example.com', 'password': 'password1'}).status_code == 401
    james = c.post('/api/auth/login', json={'email': 'james@example.com', 'password': 'newpassword'}).get_json()['token']
    c.delete_cookie('wb_token')
    assert c.get('/api/admin/resets', headers=H(admin)).get_json()['resets'] == []

    # ---- puck keys: an upload with Dave's key is Dave's, no sign-in needed
    assert c.post('/api/upload', data={'file': (io.BytesIO(track(25)), 'puck7_x.csv')}, content_type='multipart/form-data').status_code == 401, 'uploads do'
    r = c.post('/api/pucks/keys', headers=H(dave), json={'puck': 7, 'label': 'Blue puck'})
    assert r.status_code == 200 and r.get_json()['key'] and r.get_json()['puck'] == 7, r.get_json()
    key7 = r.get_json()['key']
    r = c.post('/api/upload', headers={'X-Puck-Key': key7}, data={'file': (io.BytesIO(track(25, t0=T0 + 86400_000)), 'puck7_sail.csv')}, content_type='multipart/form-data')
    assert r.status_code == 200, r.get_json()
    mine = c.get('/api/pucks/keys', headers=H(dave)).get_json()['pucks']
    assert [(p['puck'], p['label']) for p in mine] == [(7, 'Blue puck')] and mine[0]['last_seen'], mine
    assert 'key' not in mine[0], 'the key is only ever shown once'
    assert c.get('/api/pucks/keys', headers=H(james)).get_json()['pucks'] == [], 'not James\'s puck'
    owners7 = [s['owners'].get('puck7_sail.csv') for s in c.get('/api/sessions', headers=H(james)).get_json() if 'puck7_sail.csv' in s['files']]
    assert owners7 == ['Dave'], owners7
    # setting the same puck up again issues a new key and the old one stops working
    key7b = c.post('/api/pucks/keys', headers=H(dave), json={'puck': 7}).get_json()['key']
    assert c.post('/api/upload', headers={'X-Puck-Key': key7}, data={'file': (io.BytesIO(track(25)), 'puck7_old.csv')}, content_type='multipart/form-data').status_code == 401
    assert len(c.get('/api/pucks/keys', headers=H(dave)).get_json()['pucks']) == 1
    # the admin sees every key, with the owner, and can revoke one
    ap = c.get('/api/admin/pucks', headers=H(admin)).get_json()['pucks']
    assert len(ap) == 2 and ap[0]['owner']['email'] == 'dave@example.com' and ap[0]['revoked'] is None and ap[1]['revoked'], ap
    assert c.get('/api/admin/pucks', headers=H(dave)).status_code == 403
    assert c.delete(f'/api/admin/pucks/{ap[0]["id"]}', headers=H(admin)).status_code == 200
    assert c.post('/api/upload', headers={'X-Puck-Key': key7b}, data={'file': (io.BytesIO(track(25)), 'puck7_x.csv')}, content_type='multipart/form-data').status_code == 401
    assert c.get('/api/pucks/keys', headers=H(dave)).get_json()['pucks'] == []
    c.post('/api/pucks/keys', headers=H(dave), json={'puck': 8})
    assert 8 in json.loads(zipfile.ZipFile(io.BytesIO(c.get('/api/me/export', headers=H(dave)).data)).read('account.json'))['pucks']
    # Dave's puck track doesn't muddle James's checks below
    assert c.delete(f'/api/sessions/{r.get_json()["session"]}/puck7_sail.csv', headers=H(dave)).status_code == 200

    # ---- a bug in a route still answers in JSON
    r = c.get('/api/_boom', headers=H(admin))
    assert r.status_code == 500 and r.get_json() == {'error': 'Something went wrong on the server'}, r.data

    # ---- only tracks are served or removed: the sidecars and made-up names are 404, never created
    day = [s for s in c.get('/api/sessions', headers=H(james)).get_json() if 'solo_am.csv' in s['files']][0]['id']
    assert c.get(f'/api/sessions/{day}/owners.json', headers=H(james)).status_code == 404
    assert c.delete(f'/api/sessions/{day}/crew.json', headers=H(admin)).status_code == 404
    assert c.get('/api/sessions/2030-01-01_nowhere/meta', headers=H(admin)).status_code == 404
    assert c.put('/api/sessions/2030-01-01_nowhere/crew', headers=H(admin), json={'puck1': 'Bob'}).status_code == 404
    assert not os.path.exists(os.path.join(tmp, 'data', 'sessions', '2030-01-01_nowhere')), 'no folder made for a made-up session'

    # ---- a session's names, races and course: only for people who can see a track in it; changes only from an owner
    eve = signup('eve@example.com', 'Eve')          # nobody's friend
    assert c.get(f'/api/sessions/{day}/crew', headers=H(eve)).status_code == 404
    assert c.put(f'/api/sessions/{day}/crew', headers=H(eve), json={'puck1': 'Eve'}).status_code == 404
    assert c.get(f'/api/sessions/{day}/crew', headers=H(dave)).status_code == 200, 'a friend with a track there'
    assert c.put(f'/api/sessions/{day}/crew', headers=H(dave), json={'solo_am.csv': 'James'}).status_code == 200
    assert c.get('/api/sailors', headers=H(eve)).get_json() == [], 'no names from sessions Eve can\'t see'
    assert 'James' in c.get('/api/sailors', headers=H(dave)).get_json()
    # moving a session needs every owner's say-so (or the admin): Dave shares this day with James
    assert c.post(f'/api/sessions/{day}/move', headers=H(dave), json={'venue': 'unknown'}).status_code == 403
    assert c.post(f'/api/sessions/{day}/move', headers=H(eve), json={'venue': 'unknown'}).status_code in (403, 404)
    # the admin lists owners' emails per track; nobody else does
    adm = [s for s in c.get('/api/sessions', headers=H(admin)).get_json() if s['id'] == day][0]
    assert adm['owner_emails']['solo_am.csv'] == 'james@example.com' and adm['owner_emails']['dave.csv'] == 'dave@example.com', adm
    assert 'owner_emails' not in [s for s in c.get('/api/sessions', headers=H(james)).get_json() if s['id'] == day][0]

    # ---- venues: anyone names an automatic one; after that it's for whoever named it, or the admin, to change
    assert c.put('/api/venues/southport-sc', headers=H(james), json={'name': 'Not Southport'}).status_code == 403
    assert c.put('/api/venues/southport-sc', headers=H(admin), json={'name': 'Southport SC (Marine Lake)'}).status_code == 200
    r = c.post('/api/venues', headers=H(james), json={'id': 'near-5340n-00310w', 'name': 'New venue near 53.40, -3.10', 'lat': 53.40, 'lon': -3.10, 'auto': True})
    assert r.status_code == 201, r.get_json()
    assert c.put('/api/venues/near-5340n-00310w', headers=H(james), json={'name': 'West Kirby SC'}).status_code == 200
    assert c.put('/api/venues/near-5340n-00310w', headers=H(dave), json={'name': 'Dave\'s Lake'}).status_code == 403, 'named now: James\'s or the admin\'s'
    assert c.put('/api/venues/near-5340n-00310w', headers=H(james), json={'name': 'West Kirby SC'}).status_code == 200, 'whoever named it can correct it'
    # "automatic" is the server's to say, a venue can't be the size of a county, and nobody learns who made which
    r = c.post('/api/venues', headers=H(dave), json={'name': 'Everywhere', 'lat': 53.0, 'lon': -3.0, 'auto': True, 'radius_m': 20000})
    assert r.status_code == 201 and r.get_json()['auto'] is False and r.get_json()['radius_m'] == 5000 and 'by' not in r.get_json(), r.get_json()
    assert c.post('/api/venues', headers=H(dave), json={'name': 'Nowhere', 'lat': float('nan'), 'lon': -3.0}).status_code == 400
    assert c.put('/api/venues/everywhere', headers=H(james), json={'name': 'Mine now', 'lat': 0, 'lon': 0}).status_code == 403
    # an automatic venue the server made itself: anyone may name it, but not move it while they're at it
    with open(os.path.join(tmp, 'data', 'venues.json')) as f: vs = json.load(f)
    vs.append({'id': 'near-5200n-00200w', 'name': 'New venue near 52.00, -2.00', 'lat': 52.0, 'lon': -2.0, 'radius_m': 1500, 'auto': True})
    vs = [v for v in vs if v['id'] != 'everywhere']
    with open(os.path.join(tmp, 'data', 'venues.json'), 'w') as f: json.dump(vs, f)
    r = c.put('/api/venues/near-5200n-00200w', headers=H(dave), json={'name': 'The Reservoir', 'lat': 10, 'lon': 10, 'radius_m': 5000})
    assert r.status_code == 200 and (r.get_json()['name'], r.get_json()['lat'], r.get_json()['radius_m']) == ('The Reservoir', 52.0, 1500), r.get_json()
    assert all('by' not in v for v in c.get('/api/venues', headers=H(james)).get_json())

    # ---- moving a session: owners and names follow the files, renamed ones included
    r1 = upload(james, 'puck4_away.csv', track(25, 4.0, t0=T0 + 2 * 86400_000), boat='Solo 5843')
    r = c.post(f"/api/sessions/{r1['session']}/move", headers=H(james), json={'venue': 'near-5340n-00310w'})
    assert r.status_code == 200 and r.get_json()['session'].endswith('_near-5340n-00310w'), r.get_json()
    moved = r.get_json()['session']
    assert owners_json(moved)['puck4_away.csv']['email'] == 'james@example.com'
    r2 = upload(james, 'puck4_away.csv', track(25, 4.0, t0=T0 + 2 * 86400_000 + 3600_000))
    assert r2['session'] != moved
    assert c.post(f"/api/sessions/{r2['session']}/move", headers=H(james), json={'venue': 'near-5340n-00310w'}).get_json()['session'] == moved
    o = owners_json(moved)
    assert set(o) == {'puck4_away.csv', 'puck4_away-2.csv'} and o['puck4_away-2.csv']['name'] == 'James', o
    for f in ('puck4_away.csv', 'puck4_away-2.csv'): assert c.delete(f'/api/sessions/{moved}/{f}', headers=H(james)).status_code == 200

    # ---- a puck key only speaks for the puck it was issued to
    key8 = c.post('/api/pucks/keys', headers=H(dave), json={'puck': 8}).get_json()['key']
    r = c.post('/api/upload', headers={'X-Puck-Key': key8}, data={'file': (io.BytesIO(track(25, t0=T0 + 3 * 86400_000)), 'puck5_x.csv')}, content_type='multipart/form-data')
    assert r.status_code == 200 and 'puck5_x.csv' not in owners_json(r.get_json()['session']), 'not Dave\'s track: the key is for puck 8'
    assert c.delete(f"/api/sessions/{r.get_json()['session']}/puck5_x.csv", headers=H(admin)).status_code == 200

    # ================= what a stranger might try =================
    D = lambda days: T0 + days * 86400_000
    keep = {s['id'] for s in c.get('/api/sessions', headers=H(admin)).get_json()}      # everything below is cleared away again
    sess_path = lambda day, *f: os.path.join(tmp, 'data', 'sessions', day, *f)
    stats_of = lambda tok, day, f: [s for s in c.get('/api/sessions', headers=H(tok)).get_json() if s['id'] == day][0]['stats'].get(f)

    # ---- the old dock routes are gone (pucks only talk to their phone); the puck list is still there, empty
    for method, path in (('post', '/api/pucks/checkin'), ('post', '/api/pucks/7/hold'), ('get', '/api/wifi/scan'),
                         ('post', '/api/wifi/connect'), ('get', '/api/dock/status'), ('get', '/dock')):
        for hdrs in ({}, H(admin), {'X-Puck-Key': 'made-up'}):
            r = getattr(c, method)(path, headers=hdrs, **({'json': {'puck': 7, 'battery_mv': 4000, 'fw': 'x' * 100000}} if method == 'post' else {}))
            assert r.status_code in (404, 405), (path, r.status_code)
    assert c.get('/api/pucks', headers=H(james)).get_json()['pucks'] == [], 'old app builds and the viewer still get a list'
    assert c.get('/api/pucks').status_code == 401
    assert not os.path.exists(os.path.join(tmp, 'data', 'pucks.json'))

    # ---- a file can't be written outside its session folder, whatever the form says
    viewer_before = sorted(os.listdir(os.path.join(tmp, 'viewer')))
    r = upload(eve, 'zz.csv', track(6, t0=D(10)), puck='../../../viewer/zz')
    assert r['file'] == 'zz.csv' and os.path.isfile(sess_path(r['session'], 'zz.csv')), r
    for n, bad in enumerate(('..', 'puck3/../../zz', '/etc/puck1', 'puck1\\..\\zz', 'puck123', 'puck', '../puck4')):
        r = upload(eve, f'zz{n}.csv', track(6, t0=D(10) + (n + 1) * 600_000), puck=bad)
        assert r['file'] == f'zz{n}.csv' and os.path.isfile(sess_path(r['session'], r['file'])), (bad, r)
    r = upload(eve, '../../../viewer/zzname.csv', track(6, t0=D(10) + 7200_000))
    assert r['file'] == 'zzname.csv' and os.path.isfile(sess_path(r['session'], 'zzname.csv')), r
    assert sorted(os.listdir(os.path.join(tmp, 'viewer'))) == viewer_before
    strays = [p for p in glob.glob(os.path.join(tmp, '**', '*zz*'), recursive=True) if os.path.join('data', 'sessions', '20') not in p]
    assert not strays, strays
    # a real puck number still goes on the front of the name
    assert upload(eve, 'sail.csv', track(6, t0=D(10) + 9000_000), puck='Puck 12')['file'] == 'Puck 12_sail.csv'
    assert upload(eve, 'puck3_sail.csv', track(6, t0=D(10) + 9900_000), puck='puck3')['file'] == 'puck3_sail.csv'
    # and nothing bigger than a long day's track gets in
    assert wb.app.config['MAX_CONTENT_LENGTH'] == 64 * 1024 * 1024
    wb.app.config['MAX_CONTENT_LENGTH'] = 2000
    r = c.post('/api/upload', headers=H(eve), data={'file': (io.BytesIO(track(30)), 'big.csv')}, content_type='multipart/form-data')
    wb.app.config['MAX_CONTENT_LENGTH'] = 64 * 1024 * 1024
    assert r.status_code == 413 and r.get_json().get('error'), r.status_code

    # ---- a broken track is one file's problem: the lists, stats and league still load
    good = track(12, 4.0, t0=D(11)).decode().split('\n')
    huge_sog = good[300].split(','); huge_sog[3] = '1e999'
    junk = ['nan,53.65,-3.01,4.0', f'{D(11) + 1},5.3.6,-3.01,4', 'inf,1,1,1', '1e400,53.65,-3.01,4', f'{D(11) + 2},nan,nan,nan', 'x', ',,,',
            f'{D(11) + 3},91,-3.01,4', '-5,53.65,-3.01,4']
    rm = upload(dave, 'mixed.csv', '\n'.join(good[:200] + junk + good[200:300] + [','.join(huge_sog)] + good[301:]).encode())
    rb = upload(dave, 'allbad.csv', b't_ms,lat,lon,sog_kn\nnan,5.3.6,x,1\nnan,nan,nan,nan\ninf,inf,inf,inf\n')
    iso = lambda ms: real_time.strftime('%Y-%m-%dT%H:%M:%SZ', real_time.gmtime(ms / 1000))
    gpx = '<gpx><trk><trkseg>' + ''.join(
        f'<trkpt lat="{53.6503 + s * 4 / 1.943844 / 111320:.7f}" lon="-3.0102"><time>{iso(D(11) + 3600_000 + s * 1000)}</time></trkpt>' for s in range(600))
    gpx += (f'<trkpt lat="5.3.6" lon="-3.01"><time>{iso(D(11) + 3600_000)}</time></trkpt><trkpt lat="53.65" lon="-.-"><time>{iso(D(11) + 3600_000)}</time></trkpt>'
            f'<trkpt lat="53.6503" lon="-3.0102"><time>{iso(D(11) + 3600_000)}</time><speed>1e999</speed></trkpt>'
            '<trkpt lat="53.65" lon="-3.01"><time>not a time</time></trkpt></trkseg></trk></gpx>')
    rg = upload(dave, 'odd.gpx', gpx.encode())
    rx = upload(dave, 'badfirst.gpx', b'<gpx><trkpt lat="5.3.6" lon="1.2.3"><time>2026-13-45T99:00:00Z</time></trkpt></gpx>')
    for path in ('/api/sessions', '/api/stats', '/api/stats?period=year', '/api/league', '/api/league?period=month'):
        r = c.get(path, headers=H(dave)); assert r.status_code == 200, (path, r.status_code, r.data[:200])
        assert 'NaN' not in r.get_data(as_text=True) and 'Infinity' not in r.get_data(as_text=True), path
    st = stats_of(dave, rm['session'], 'mixed.csv')
    assert st and abs(st['dist_nm'] - 0.8) < 0.03 and st['points'] == 721, st            # the good rows all count; the junk doesn't
    assert stats_of(dave, rb['session'], 'allbad.csv') is None and stats_of(dave, rx['session'], 'badfirst.gpx') is None
    st = stats_of(dave, rg['session'], 'odd.gpx')
    assert st and abs(st['dist_nm'] - 0.666) < 0.03, st
    # a file the server can't work out at all (here: stats blowing up) is left out and remembered, not a 500
    real_compute = wb.trackstats.compute_stats
    def boom(*a, **k): raise RuntimeError('on purpose')
    wb.trackstats.compute_stats = boom
    rz = upload(dave, 'boom.csv', track(8, t0=D(11) + 7200_000))
    assert c.get('/api/sessions', headers=H(dave)).status_code == 200 and c.get('/api/league', headers=H(dave)).status_code == 200
    wb.trackstats.compute_stats = real_compute
    assert stats_of(dave, rz['session'], 'boom.csv') is None and owners_json(rz['session'], 'stats')['boom.csv']['_none'] is True

    # ---- distance is measured in hops of a second or more: 10 Hz GPS jitter isn't miles
    rows = ['t_ms,lat,lon,sog_kn']
    for i in range(10 * 60 * 10):       # ten minutes at 10 Hz, 4 kn north, every fix thrown a metre east or west
        rows.append(f'{D(12) + i * 100},{53.6503 + i * 0.1 * 4 / 1.943844 / 111320:.7f},{-3.0102 + (0.000015 if i % 2 else -0.000015):.7f},4.0')
    rj = upload(eve, 'jitter.csv', '\n'.join(rows).encode())
    st = stats_of(eve, rj['session'], 'jitter.csv')
    assert abs(st['dist_nm'] - 0.667) < 0.02 and abs(st['avg_kn'] - 4.0) < 0.01 and st['moving_s'] >= 598, st
    # delete a track and send another the same size: the numbers are the new one's
    fast, slow = track(10, 4.0, t0=D(13)), track(10, 2.0, t0=D(13))
    slow = slow.ljust(len(fast), b'\n'); assert len(fast) == len(slow)
    rs = upload(eve, 'same.csv', fast)
    assert abs(stats_of(eve, rs['session'], 'same.csv')['dist_nm'] - 0.667) < 0.02
    assert c.delete(f"/api/sessions/{rs['session']}/same.csv", headers=H(eve)).status_code == 200
    assert upload(eve, 'same.csv', slow)['session'] == rs['session']
    assert abs(stats_of(eve, rs['session'], 'same.csv')['dist_nm'] - 0.333) < 0.02, 'not the old file\'s numbers'

    # ---- sailing the same day as a stranger doesn't show you their names, or let you undo their work
    rd = upload(dave, 'puck2_dave.csv', track(10, t0=D(14)), visibility='private')
    sd = rd['session']; U = lambda what: f'/api/sessions/{sd}/{what}'
    assert c.put(U('crew'), headers=H(dave), json={'puck2': 'Dave B'}).status_code == 200
    races1 = [{'name': 'Race 1', 'start': D(14), 'end': D(14) + 300_000}]
    assert c.put(U('races'), headers=H(dave), json=races1).status_code == 200
    meta1 = {'marks': [{'id': 'm1', 'name': 'Windward', 'lat': 53.651, 'lon': -3.01}], 'lines': [], 'gun': D(14),
             'fixes': [{'k': 'puck2', 't': D(14) + 5000, 'kind': 'Tack'}]}
    assert c.put(U('meta'), headers=H(dave), json=meta1).status_code == 200
    assert c.get(U('crew'), headers=H(eve)).status_code == 404, 'nothing of hers there yet'
    assert upload(eve, 'eve.csv', track(10, t0=D(14) + 60_000))['session'] == sd
    assert [s['files'] for s in c.get('/api/sessions', headers=H(eve)).get_json() if s['id'] == sd] == [['eve.csv']]
    assert c.get(U('crew'), headers=H(eve)).get_json() == {'eve.csv': 'Eve'}, 'no file name or sailor of Dave\'s private track'
    assert 'Dave B' not in c.get('/api/sailors', headers=H(eve)).get_json() and 'Dave B' in c.get('/api/sailors', headers=H(dave)).get_json()
    meta_e = c.get(U('meta'), headers=H(eve)).get_json()
    assert meta_e['fixes'] == [] and len(meta_e['marks']) == 1, 'the day\'s course is shared; corrections to his track aren\'t'
    for what in ('crew', 'meta', 'races'): assert 'dave' not in c.get(U(what), headers=H(eve)).get_data(as_text=True).lower()
    # crew: only her own boat's name is hers to set
    r = c.put(U('crew'), headers=H(eve), json={'puck2': 'Hacked', 'puck2_dave.csv': 'Hacked', 'nothing.csv': 'x', 'eve.csv': 'Eve T'})
    assert r.status_code == 200 and r.get_json() == {'eve.csv': 'Eve T'}, r.get_json()
    assert owners_json(sd, 'crew') == {'puck2': 'Dave B', 'eve.csv': 'Eve T'}
    assert c.put(U('crew'), headers=H(eve), json={}).status_code == 200 and owners_json(sd, 'crew') == {'puck2': 'Dave B'}
    # races: she can add one, not wipe or change his
    assert c.put(U('races'), headers=H(eve), json=[]).status_code == 403
    assert c.put(U('races'), headers=H(eve), json=[{**races1[0], 'name': 'Mine now'}]).status_code == 403
    race2 = {'name': 'Race 2', 'start': D(14) + 600_000, 'end': D(14) + 900_000}
    assert c.put(U('races'), headers=H(eve), json=races1 + [race2]).status_code == 200
    assert [r['name'] for r in owners_json(sd, 'races')] == ['Race 1', 'Race 2']
    # course: the same. Her own corrections are saved; his stay, unseen and untouched
    assert c.put(U('meta'), headers=H(eve), json={'marks': [], 'fixes': [], 'lines': []}).status_code == 403
    assert c.put(U('meta'), headers=H(eve), json={**meta_e, 'gun': D(14) + 60_000}).status_code == 403
    wx = {'src': 'open-meteo', 'pts': [[D(14), 270, 12, 15]]}
    r = c.put(U('meta'), headers=H(eve), json={**meta_e, 'weather': wx, 'fixes': [{'k': 'eve.csv', 't': D(14) + 70_000, 'kind': 'Gybe'}, {'k': 'puck2', 't': 1, 'kind': 'none'}]})
    assert r.status_code == 200 and [f['k'] for f in r.get_json()['fixes']] == ['eve.csv'] and r.get_json()['weather']['pts'], r.get_json()
    saved = owners_json(sd, 'meta')
    assert sorted((f['k'], f['kind']) for f in saved['fixes']) == [('eve.csv', 'Gybe'), ('puck2', 'Tack')] and saved['gun'] == D(14) and len(saved['marks']) == 1, saved
    assert c.put(U('meta'), headers=H(eve), json={**meta_e, 'weather': {**wx, 'src': 'again'}, 'fixes': [{'k': 'eve.csv', 't': D(14) + 70_000, 'kind': 'Gybe'}]}).status_code == 200, 'the wind she added is hers to refresh'
    # Dave still runs his own day, and sees only what's his
    assert c.put(U('races'), headers=H(dave), json=races1).status_code == 200 and len(owners_json(sd, 'races')) == 1
    assert c.get(U('crew'), headers=H(dave)).get_json() == {'puck2': 'Dave B'}
    assert [f['k'] for f in c.get(U('meta'), headers=H(dave)).get_json()['fixes']] == ['puck2']
    assert len(c.get(U('meta'), headers=H(admin)).get_json()['fixes']) == 2, 'the admin sees it all'
    # friends who share a day still work on its course together (James can see Dave's friends-visible track)
    rf = upload(dave, 'shared.csv', track(10, t0=D(16))); upload(james, 'jshared.csv', track(10, t0=D(16) + 60_000))
    UF = lambda what: f"/api/sessions/{rf['session']}/{what}"
    assert c.put(UF('races'), headers=H(dave), json=races1).status_code == 200 and c.put(UF('races'), headers=H(james), json=[]).status_code == 200
    assert set(c.get(UF('crew'), headers=H(james)).get_json()) == {'shared.csv', 'jshared.csv'}
    assert c.put(UF('crew'), headers=H(james), json={'shared.csv': 'Not Dave', 'jshared.csv': 'Jim'}).get_json() == {'shared.csv': 'Dave', 'jshared.csv': 'Jim'}
    # a track that's deleted takes its name with it: the next file of that name doesn't inherit the sailor
    assert c.delete(U('puck2_dave.csv'), headers=H(dave)).status_code == 200
    assert owners_json(sd, 'crew') == {} and [f['k'] for f in owners_json(sd, 'meta')['fixes']] == ['eve.csv']

    # ---- a track can't be planted on someone else's account
    r = upload(eve, 'plant.csv', track(10, t0=D(15)), owner_name='Dave', owner_email='dave@example.com')
    assert owners_json(r['session'])['plant.csv'] == {'name': 'Eve', 'email': 'eve@example.com', 'visibility': 'friends'}, owners_json(r['session'])
    r2 = upload(eve, 'plant2.csv', track(10, t0=D(15) + 3600_000), owner_name='X', owner_email='nobody@example.com')
    assert owners_json(r2['session'])['plant2.csv']['email'] == 'eve@example.com' and set(r) == set(r2), 'same answer whether or not the email has an account'
    assert 'plant.csv' not in [f for s in c.get('/api/sessions', headers=H(dave)).get_json() for f in s['mine']]
    # a friend's puck on your phone still files as theirs, and the admin can file for anyone
    r = upload(james, 'lend.csv', track(10, t0=D(15) + 7200_000), owner_name='Dave', owner_email='dave@example.com')
    assert owners_json(r['session'])['lend.csv']['email'] == 'dave@example.com' and owners_json(r['session'])['lend.csv']['name'] == 'Dave'
    r = upload(admin, 'club.csv', track(10, t0=D(15) + 10800_000), owner_email='eve@example.com')
    assert owners_json(r['session'])['club.csv']['email'] == 'eve@example.com'

    # ---- tracks are handed over as plain downloads, never as a page a browser would run
    upload(eve, 'evil.gpx', b'<html xmlns="http://www.w3.org/1999/xhtml"><script>alert(1)</script><trkpt lat="53.65" lon="-3.01"><time>2026-10-10T10:00:00Z</time></trkpt></html>')
    evil = [s['id'] for s in c.get('/api/sessions', headers=H(eve)).get_json() if 'evil.gpx' in s['files']][0]
    r = c.get(f'/api/sessions/{evil}/evil.gpx', headers=H(eve))
    assert r.status_code == 200 and r.mimetype == 'application/octet-stream' and r.headers['X-Content-Type-Options'] == 'nosniff' and 'attachment' in r.headers['Content-Disposition'], dict(r.headers)
    assert c.get('/api/sessions', headers=H(eve)).headers['X-Content-Type-Options'] == 'nosniff' and c.get('/').mimetype == 'text/html'

    # ---- numbers that aren't numbers are refused, not stored and not a crash
    c.put(U('races'), headers=H(eve), json=[race2])
    for what, body in (('races', '[{"name":"R","start":1e999,"end":2e999}]'), ('races', '[{"start":NaN,"end":Infinity}]'), ('races', '[{"start":1,"end":-Infinity}]'),
                       ('meta', '{"gun":1e999}'), ('meta', '{"weather":{"pts":[[1,NaN,5,null]]}}'), ('meta', '{"marks":[{"lat":1e999,"lon":0}]}'), ('crew', '{"eve.csv":NaN}')):
        r = c.put(U(what), headers=H(eve), data=body, content_type='application/json')
        assert r.status_code == 400 and r.get_json().get('error'), (what, body, r.status_code)
    assert c.post('/api/venues', headers=H(eve), data='{"name":"N","lat":1e999,"lon":NaN}', content_type='application/json').status_code == 400
    assert [r['name'] for r in owners_json(sd, 'races')] == ['Race 2'], 'what was saved is still there'
    assert c.put(U('races'), headers=H(eve), json=[{'name': 'Big', 'start': 1, 'end': 10 ** 30}, 'x', None, {'start': 'a'}]).status_code == 200, 'odd rows are dropped as before'

    # ---- sign-ins run out, and a new password ends the others
    DAY = 86400_000
    d1, d2, d3, d4 = (login('dave@example.com', 'password1').get_json()['token'] for _ in range(4))
    db('UPDATE tokens SET created=created-?, last_used=NULL WHERE hash=?', 400 * DAY, accounts._hash(d2))
    db('UPDATE tokens SET created=created-?, last_used=? WHERE hash=?', 400 * DAY, int(real_time.time() * 1000) - 10 * DAY, accounts._hash(d3))
    assert c.get('/api/stats', headers=H(d2)).status_code == 401, 'not used for over a year'
    assert c.get('/api/stats', headers=H(d1)).status_code == 200 and c.get('/api/stats', headers=H(d3)).status_code == 200, 'in use: stays signed in'
    assert c.post('/api/auth/password', headers=H(d1), json={'old': 'nope', 'new': 'password2'}).status_code == 400
    assert c.post('/api/auth/password', headers=H(d1), json={'old': 'password1', 'new': 'password2'}).status_code == 200
    assert c.get('/api/stats', headers=H(d1)).status_code == 200, 'the phone that changed it stays in'
    assert [c.get('/api/stats', headers=H(t)).status_code for t in (d3, d4, dave)] == [401, 401, 401], 'every other sign-in is out'
    assert login('dave@example.com', 'password1').status_code == 401 and login('dave@example.com', 'password2').status_code == 200
    ids = {u['email']: u['id'] for u in c.get('/api/admin/users', headers=H(admin)).get_json()['users']}
    assert c.post(f"/api/admin/users/{ids['dave@example.com']}", headers=H(admin), json={'password': 'password3'}).status_code == 200
    assert c.get('/api/stats', headers=H(d1)).status_code == 401, 'the admin set a new password: signed out everywhere'
    assert c.post(f"/api/admin/users/{ids['admin@example.com']}", headers=H(admin), json={'password': 'admin-password'}).status_code == 200
    assert c.get('/api/admin/users', headers=H(admin)).status_code == 200, 'the admin changing their own stays in'
    dave = login('dave@example.com', 'password3').get_json()['token']

    # ---- wrong passwords from somewhere else don't lock you out; made-up addresses don't dodge the brake
    A, B, T = '203.0.113.5', '198.51.100.7', '198.51.100.99'
    accounts._attempts.clear()
    codes = []
    for i in range(8):
        codes.append(login('dave@example.com', f'guess-{i}', **FROM(A)).status_code); clock.skew += 61
    assert codes == [401] * 8, codes
    assert login('dave@example.com', 'password3', **FROM(A)).status_code == 429, 'the guesser\'s address has had its tries'
    assert login('dave@example.com', 'password3', **FROM(B)).status_code == 200, 'Dave, at home with the right password, gets in'
    for who in ('admin@example.com',):
        for i in range(8): login(who, f'guess-{i}', **FROM(A)); clock.skew += 61
        assert login(who, 'admin-password', **FROM(B)).status_code == 200, 'nor is the admin locked out'
    # quick-fire guesses are told to wait a little longer each time, without the server sleeping on it
    accounts._attempts.clear()
    t_start = real_time.time()
    quick = [login('dave@example.com', 'guess', **FROM(A)) for _ in range(6)]
    assert [r.status_code for r in quick[:3]] == [401] * 3 and quick[3].status_code == 429 and quick[3].get_json()['wait_s'] >= 1, [r.status_code for r in quick]
    assert real_time.time() - t_start < 2.5
    # headers from a stranger's own connection are not believed...
    accounts._attempts.clear()
    for i in range(20): login(f'x{i}@example.com', 'guess', headers={'CF-Connecting-IP': f'192.0.2.{i}', 'X-Forwarded-For': f'192.0.2.{i + 100}'}, **FROM(A))
    assert login('dave@example.com', 'password3', headers={'CF-Connecting-IP': '192.0.2.200'}, **FROM(A)).status_code == 429, 'twenty wrong tries from one address, whatever it claimed'
    # ...but through the tunnel (a connection from this machine) each sailor's own address is what counts
    for i in range(20): login(f'y{i}@example.com', 'guess', headers={'CF-Connecting-IP': T})
    assert login('dave@example.com', 'password3', headers={'CF-Connecting-IP': T}).status_code == 429
    assert login('dave@example.com', 'password3', headers={'CF-Connecting-IP': B}).status_code == 200, 'one guesser behind the tunnel doesn\'t block everyone'
    # the browser's cookie is https-only behind the tunnel, and a stranger can't claim to be the tunnel
    body = {'email': 'dave@example.com', 'password': 'password3', 'cookie': True}
    assert 'Secure' in c.post('/api/auth/login', json=body, headers={'X-Forwarded-Proto': 'https', 'CF-Connecting-IP': B}).headers['Set-Cookie']
    assert 'Secure' not in c.post('/api/auth/login', json=body, headers={'X-Forwarded-Proto': 'https'}, **FROM(B)).headers['Set-Cookie']
    assert 'Secure' not in c.post('/api/auth/login', json=body).headers['Set-Cookie'], 'plain http on the home network still works'
    c.delete_cookie('wb_token'); accounts._attempts.clear(); clock.skew = 0

    # ---- the admin account: not for whoever signs up with the admin's email once the server is in use
    accounts.ADMIN_EMAIL = 'boss@example.com'
    try:
        r = c.post('/api/auth/signup', json={'email': 'boss@example.com', 'name': 'Boss', 'password': 'password1'})
        assert r.status_code == 200 and r.get_json()['user']['role'] == 'user', r.get_json()
        os.environ['WAKEBACK_ADMIN_PASSWORD'] = 'short'; accounts.ensure_admin()
        assert login('boss@example.com', 'short').status_code == 401
        # WAKEBACK_ADMIN_PASSWORD makes the admin at start-up; whoever squatted on the email loses it
        os.environ['WAKEBACK_ADMIN_PASSWORD'] = 'from-the-compose-file'; accounts.ensure_admin()
        assert c.get('/api/stats', headers=H(r.get_json()['token'])).status_code == 401 and login('boss@example.com', 'password1').status_code == 401
        assert login('boss@example.com', 'from-the-compose-file').get_json()['user']['role'] == 'admin'
        accounts.ADMIN_EMAIL = 'chief@example.com'; accounts.ensure_admin()
        chief = login('chief@example.com', 'from-the-compose-file').get_json()
        assert chief['user']['role'] == 'admin' and chief['user']['status'] == 'active'
        # an admin who is already there is left alone, password and all (the live server keeps working as it is)
        assert c.post('/api/auth/password', headers=H(chief['token']), json={'old': 'from-the-compose-file', 'new': 'my-own-password'}).status_code == 200
        accounts.ensure_admin()
        assert login('chief@example.com', 'my-own-password').status_code == 200 and c.get('/api/admin/users', headers=H(chief['token'])).status_code == 200
    finally:
        accounts.ADMIN_EMAIL = 'admin@example.com'; os.environ.pop('WAKEBACK_ADMIN_PASSWORD', None)
    for u in c.get('/api/admin/users', headers=H(admin)).get_json()['users']:
        if u['email'] in ('boss@example.com', 'chief@example.com'): assert c.delete(f"/api/admin/users/{u['id']}", headers=H(admin)).status_code == 200
    # the placeholder in docker-compose.yml turns accounts on but is nobody's admin email
    import subprocess
    out = subprocess.run([sys.executable, '-c', 'import accounts; print(accounts.ENABLED, repr(accounts.ADMIN_EMAIL))'], cwd=os.path.join(tmp, 'server'),
                         env={**os.environ, 'WAKEBACK_ADMIN': 'You@Example.com'}, capture_output=True, text=True).stdout.strip()
    assert out == "True ''", out
    # two sign-ups for one email at once: the second gets the usual answer, not a crash
    assert c.post('/api/auth/signup', json={'email': 'eve@example.com', 'name': 'Eve 2', 'password': 'password1'}).status_code == 409
    accounts._attempts.clear()

    # ---- clear away everything these checks uploaded
    for s in c.get('/api/sessions', headers=H(admin)).get_json():
        if s['id'] in keep: continue
        for f in s['files']: assert c.delete(f"/api/sessions/{s['id']}/{f}", headers=H(admin)).status_code == 200
    assert {s['id'] for s in c.get('/api/sessions', headers=H(admin)).get_json()} == keep

    # ---- the admin deletes a user: the account goes, the tracks stay as club tracks owned by name
    tom = signup('tom@example.com', 'Tom')
    rt = upload(tom, 'tom.csv', track(25, t0=T0 + 5 * 86400_000))
    tid = [u['id'] for u in c.get('/api/admin/users', headers=H(admin)).get_json()['users'] if u['email'] == 'tom@example.com'][0]
    assert c.delete(f'/api/admin/users/{tid}', headers=H(eve)).status_code == 403
    r = c.delete(f'/api/admin/users/{tid}', headers=H(admin))
    assert r.status_code == 200 and r.get_json()['tracks_kept'] == 1, r.get_json()
    assert owners_json(rt['session'])['tom.csv'] == {'name': 'Tom', 'visibility': 'friends'}
    s_tom = [s for s in c.get('/api/sessions', headers=H(eve)).get_json() if s['id'] == rt['session']]
    assert s_tom and s_tom[0]['owners']['tom.csv'] == 'Tom' and 'tom.csv' in s_tom[0]['mine'], 'a club track now: everyone sees it'
    assert c.get('/api/stats', headers=H(tom)).status_code == 401
    assert c.delete(f"/api/sessions/{rt['session']}/tom.csv", headers=H(admin)).status_code == 200

    # ---- with accounts off, the account-only routes don't exist
    accounts.ENABLED = False
    try:
        assert c.post('/api/auth/signup', json={'email': 'x@example.com', 'name': 'X', 'password': 'password1'}).status_code == 404
        assert c.get('/api/friends').status_code == 404 and c.get('/api/pucks/keys').status_code == 404
        assert c.post('/api/auth/forgot', json={'email': 'x@example.com'}).status_code == 404
        assert c.get('/api/sessions').status_code == 200, 'everything else works without a sign-in'
    finally:
        accounts.ENABLED = True

    # ---- export: account details and only your own tracks
    r = c.get('/api/me/export', headers=H(james))
    assert r.status_code == 200 and r.mimetype == 'application/zip'
    z = zipfile.ZipFile(io.BytesIO(r.data))
    names = sorted(z.namelist())
    assert [n.split('/')[-1] for n in names if n.startswith('tracks/')] == ['mirror_pm.csv', 'solo_am.csv', 'test_2min.csv'], names
    acc = json.loads(z.read('account.json'))
    assert acc['email'] == 'james@example.com' and acc['friends'] == ['Dave'] and len(acc['tracks']) == 3
    assert 'pw' not in acc and 'dave@example.com' not in z.read('account.json').decode(), 'no password hash, no friends\' emails'

    # ---- delete account: needs the password; takes the account and its tracks, leaves other people's
    assert c.delete('/api/me', headers=H(james), json={'password': 'wrong'}).status_code == 400
    assert c.delete('/api/me', headers=H(admin), json={'password': 'password1'}).status_code == 400, 'the admin can\'t delete itself'
    r = c.delete('/api/me', headers=H(james), json={'password': 'newpassword'})
    assert r.status_code == 200 and r.get_json()['tracks'] == 3, r.get_json()
    c.delete_cookie('wb_token')
    assert c.get('/api/stats', headers=H(james)).status_code == 401
    assert c.post('/api/auth/login', json={'email': 'james@example.com', 'password': 'newpassword'}).status_code == 401
    left = c.get('/api/sessions', headers=H(admin)).get_json()
    assert [f for s in left for f in s['files']] == ['dave.csv'], left
    assert c.get('/api/friends', headers=H(dave)).get_json()['friends'] == []

    # ---- the admin locked out: WAKEBACK_ADMIN_RESET sets the password at start-up
    os.environ['WAKEBACK_ADMIN_RESET'] = 'rescued-password'
    accounts.apply_admin_reset()
    assert c.post('/api/auth/login', json={'email': 'admin@example.com', 'password': 'rescued-password'}).status_code == 200
    print('server: all checks passed')
finally:
    shutil.rmtree(tmp, ignore_errors=True)
