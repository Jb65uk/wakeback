// Two-way sync between the phone's dock and your WakeBack server (server/app.py),
// using only the server's existing endpoints — nothing new needed on the server.
//
// Venues first (so both sides file tracks under the same venue), then per session (date + venue):
//   tracks  — anything missing on either side is copied across (same file names), with their owner.
//             Two different tracks that happen to share a name (two phones started in the same minute) are
//             both kept: mine goes up under the name the server gives it, theirs comes down.
//   sharing / boat of my own tracks — whatever was changed here and hasn't reached the server yet is sent
//             on every sync until it has (so "private" here is never still "friends" there); otherwise the
//             server's setting (changed on my other device) is taken
//   deletes — a track deleted on this phone isn't fetched again, and my own is deleted from the server too
//   crew    — merged three ways against the names as they stood after the last sync, so only what this
//             device actually changed is sent (two devices no longer flip a name back and forth)
//   races / course (marks, lines, gun, corrections) — copied to whichever side has none;
//             if both sides have a different one, you choose which to keep
//
// Your own sails follow you: one you recorded on your phone comes down to your tablet as yours (not as
// a mate's), and syncNew() does all of this without being asked, for the days whose tracks differ.
//
// Every reply that isn't what WakeBack sends (a Cloudflare or Wi-Fi login page answering 200 with HTML, a
// list where an object should be) becomes a SyncException, as does a 401 (signedOut: sign in again).
import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:http/http.dart' as http;

import '../dock/store.dart';

class SyncException implements Exception {
  final String message;
  final bool signedOut; // the server no longer accepts our token
  /// This device has no internet (as opposed to the server being down or saying no).
  final bool offline;

  /// The technical error behind a plain-English message, for the Details line.
  final String? detail;

  /// The HTTP status when the server itself said no (400 and up); 0 when it never answered properly.
  final int status;
  const SyncException(this.message, {this.signedOut = false, this.offline = false, this.detail, this.status = 0});

  /// The address answered, but not with what a WakeBack server sends.
  factory SyncException.notWakeBack(String detail) => SyncException(
      'Something answered for the WakeBack server, but it wasn\'t the server (a sign-in or Wi-Fi login page in the way?). Your sails are safe; it will try again later.',
      detail: detail);
  @override
  String toString() => message;

  /// A network failure in plain English: your sails are safe either way.
  factory SyncException.network(Object e) {
    final d = '$e';
    final noNet = d.contains('Failed host lookup') || d.contains('Network is unreachable') || d.contains('No address associated') || d.contains('errno = 101') || d.contains('errno = 7)');
    return SyncException(
      noNet ? 'No internet on this device. Your sails are safe and will sync when you\'re back online.' : 'The WakeBack server isn\'t answering. Your sails are safe; it will try again later.',
      offline: noNet,
      detail: d,
    );
  }
}

class DayCompare {
  final String day;

  /// The sailing date ('2026-10-03') and venue name, for showing the day to a person.
  final String date, venueName;
  final List<String> phoneOnly, serverOnly, both;

  /// Who sent each of the server's tracks (names only) and how they're shared, so downloads keep both.
  final Map<String, String> serverOwners, serverSharing, serverBoats;

  /// The server's tracks it counts as the signed-in person's own.
  final Set<String> serverMine;

  /// On the server but deleted on this phone: never fetched again (and left out of [serverOnly]).
  final List<String> deletedHere;

  /// In [both] by name, but not the same track: mine here (never sent) and somebody else's there.
  final List<String> clashes;

  /// When the two lists were read (ms), so a setting changed on the phone since isn't judged by old news.
  final int takenMs;
  const DayCompare(this.day, this.phoneOnly, this.serverOnly, this.both,
      {this.serverOwners = const {},
      this.serverSharing = const {},
      this.serverBoats = const {},
      this.serverMine = const {},
      this.date = '',
      this.venueName = '',
      this.deletedHere = const [],
      this.clashes = const [],
      this.takenMs = 0});
  bool get onServer => serverOnly.isNotEmpty || both.isNotEmpty;
  bool get tracksInSync => phoneOnly.isEmpty && serverOnly.isEmpty && clashes.isEmpty;
}

class SyncReport {
  int up = 0, down = 0;
  final List<String> changed = []; // human-readable notes
  final List<String> conflicts = []; // 'races' / 'meta' that differ and need a choice

  /// Days whose course differs on both sides (syncNew leaves those for the Sync page).
  final List<String> conflictDays = [];
}

/// Deep equality for decoded JSON, comparing numbers by value (5 == 5.0).
bool jsonEq(Object? a, Object? b) {
  if (a is num && b is num) return a == b;
  if (a is Map && b is Map) {
    if (a.length != b.length) return false;
    for (final k in a.keys) {
      if (!b.containsKey(k) || !jsonEq(a[k], b[k])) return false;
    }
    return true;
  }
  if (a is List && b is List) {
    if (a.length != b.length) return false;
    for (var i = 0; i < a.length; i++) {
      if (!jsonEq(a[i], b[i])) return false;
    }
    return true;
  }
  return a == b;
}

bool _metaEmpty(Map m) =>
    ((m['marks'] as List?)?.isEmpty ?? true) &&
    ((m['lines'] as List?)?.isEmpty ?? true) &&
    ((m['fixes'] as List?)?.isEmpty ?? true) &&
    !pyTruthy(m['gun']) &&
    m['weather'] == null;

class ServerSync {
  final String base;
  final DockStore store;
  final String? token;
  ServerSync(String url, this.store, {this.token}) : base = url.trim().replaceAll(RegExp(r'/+$'), '');

  /// Called (with the token that was used) whenever the server answers 401 to any call: the sign-in is no
  /// longer good there (expired after long disuse, or the password was changed on another device). The app
  /// signs out here so nothing keeps failing with it.
  static void Function(String? token)? onSignedOut;

  Uri _u(String p) => Uri.parse('$base$p');
  Map<String, String> get _auth => token == null ? const {} : {'Authorization': 'Bearer $token'};
  Map<String, String> get _authJson => {..._auth, 'Content-Type': 'application/json'};

  Future<http.Response> _go(Future<http.Response> f, {Duration timeout = const Duration(seconds: 20)}) async {
    try {
      final r = await f.timeout(timeout);
      if (r.statusCode == 401) {
        onSignedOut?.call(token);
        throw const SyncException('Please sign in to your WakeBack account (You tab)', signedOut: true, status: 401);
      }
      if (r.statusCode == 301 || r.statusCode == 302) {
        throw const SyncException('Something in front of the server (Cloudflare Access?) is asking for its own login. Limit it to /admin.');
      }
      if (r.statusCode >= 400) {
        String msg;
        try {
          msg = '${(jsonDecode(utf8.decode(r.bodyBytes)) as Map)['error']}';
        } catch (_) {
          msg = 'HTTP ${r.statusCode}';
        }
        throw SyncException('Server said: $msg', status: r.statusCode);
      }
      return r;
    } on TimeoutException {
      throw const SyncException('The WakeBack server didn\'t answer in time. Your sails are safe; it will try again later.', detail: 'timed out');
    } on SyncException {
      rethrow;
    } catch (e) {
      throw SyncException.network(e);
    }
  }

  /// A reply's JSON. A 200 that isn't JSON at all (a login page from something in front of the server) is a
  /// SyncException like any other failure, so nothing is left waiting on it.
  Object? _decode(http.Response r) {
    try {
      return jsonDecode(utf8.decode(r.bodyBytes));
    } catch (_) {
      throw SyncException.notWakeBack('HTTP ${r.statusCode}, ${r.headers['content-type'] ?? 'no content type'}: not JSON');
    }
  }

  Future<Object?> _getJson(String p) async => _decode(await _go(http.get(_u(p), headers: _auth)));

  Future<Object?> _putJson(String p, Object value) async => _decode(await _go(http.put(_u(p), headers: _authJson, body: jsonEncode(value))));

  /// A reply that must be a JSON object.
  Future<Map<String, dynamic>> _getMap(String p) async {
    final j = await _getJson(p);
    if (j is! Map) throw SyncException.notWakeBack('expected an object from $p');
    return j.map((k, v) => MapEntry('$k', v));
  }

  /// Your totals on the server (?period=month|year|all, and optionally just one boat).
  Future<Map<String, dynamic>> myStats(String period, {String boat = ''}) =>
      _getMap('/api/stats?period=$period${boat.isEmpty ? '' : '&boat=${Uri.encodeQueryComponent(boat)}'}');

  /// The friends' league from the server: {people: ranked, 'me' flagged; classes: the boat classes on the board}.
  Future<Map<String, dynamic>> leagueTable(String period, {String cls = ''}) =>
      _getMap('/api/league?period=$period${cls.isEmpty ? '' : '&cls=${Uri.encodeQueryComponent(cls)}'}');

  /// Change a track's settings on the server ({'visibility': 'friends'|'private'}, {'boat': ...}). Once the
  /// server has them they're no longer owed to it; if this fails they stay owed and every sync tries again.
  Future<void> setTrack(String day, String file, Map<String, dynamic> settings) async {
    await _go(http.post(_u('/api/sessions/$day/tracks/$file'), headers: _authJson, body: jsonEncode(settings)));
    await store.clearDirty(day, file, settings.keys);
  }

  /// Remove one of my tracks from the server (the owner or the admin only; 404 = it was never there).
  Future<void> deleteTrack(String day, String file) async {
    await _go(http.delete(_u('/api/sessions/${Uri.encodeComponent(day)}/${Uri.encodeComponent(file)}'), headers: _auth));
  }

  /// Which server and whose account this sync is with: the 'synced' flags on tracks only mean something for that one.
  String get _scope => '$base|${store.ownerEmail.trim().toLowerCase()}';

  /// Same track on both sides? Told from the size where the server gives one ('sizes' in its session list),
  /// else from what both sides worked out from the file (points, first and last time). If neither can be
  /// compared, it's taken to be the same.
  static bool _differ(Object? serverSize, int? phoneSize, Object? serverStats, Object? phoneStats) {
    if (serverSize is num && phoneSize != null) return serverSize != phoneSize;
    if (serverStats is! Map || phoneStats is! Map) return false;
    for (final k in const ['points', 'start_ms', 'end_ms']) {
      final a = serverStats[k], b = phoneStats[k];
      if (a is num && b is num && a != b) return true;
    }
    return false;
  }

  /// Is this a WakeBack dock/server? Returns its session list.
  Future<List<Map<String, dynamic>>> serverSessions() async {
    final j = await _getJson('/api/sessions');
    if (j is! List) throw const SyncException('That address answered, but it isn\'t a WakeBack server');
    return j.whereType<Map>().map((e) => e.cast<String, dynamic>()).toList();
  }

  /// Make the phone's and the server's venue lists match. Returns how many changed.
  /// Missing on either side: copied across (same id). Both have it: a named venue beats an automatic
  /// "New venue near…"; if both are named differently, the server's name wins.
  Future<int> syncVenues() async {
    final sj = await _getJson('/api/venues');
    if (sj is! List) throw const SyncException('That address answered, but it isn\'t a WakeBack server');
    final server = {for (final v in sj.whereType<Map>()) '${v['id']}': v.cast<String, dynamic>()};
    final phone = {for (final v in await store.venues()) '${v['id']}': v};
    var changed = 0;
    for (final v in phone.values) {
      final s = server[v['id']];
      if (s == null) {
        await _go(http.post(_u('/api/venues'), headers: _authJson, body: jsonEncode(v)));
        changed++;
      } else if (s['name'] != v['name']) {
        if (s['auto'] == true && v['auto'] != true) {
          await _putJson('/api/venues/${Uri.encodeComponent('${v['id']}')}', {'name': v['name']});
        } else {
          await store.upsertVenue(s);
        }
        changed++;
      }
    }
    for (final s in server.values) {
      if (!phone.containsKey(s['id'])) {
        await store.upsertVenue(s);
        changed++;
      }
    }
    return changed;
  }

  Future<List<DayCompare>> compare() async {
    await store.useSyncScope(_scope);
    await syncVenues();
    final taken = DateTime.now().millisecondsSinceEpoch;
    final ss = await serverSessions();
    final server = {for (final s in ss) '${s['id']}': ((s['files'] as List?) ?? const []).map((e) => '$e').toSet()};
    final owners = {
      for (final s in ss) '${s['id']}': {for (final e in ((s['owners'] as Map?) ?? const {}).entries) '${e.key}': '${e.value}'}
    };
    final sharing = {
      for (final s in ss) '${s['id']}': {for (final e in ((s['sharing'] as Map?) ?? const {}).entries) '${e.key}': '${e.value}'}
    };
    final boats = {
      for (final s in ss) '${s['id']}': {for (final e in ((s['boats'] as Map?) ?? const {}).entries) '${e.key}': '${e.value}'}
    };
    final mine = {for (final s in ss) '${s['id']}': ((s['mine'] as List?) ?? const []).map((e) => '$e').toSet()};
    final ps = await store.sessions();
    final phone = {for (final s in ps) '${s['id']}': ((s['files'] as List?) ?? const []).map((e) => '$e').toSet()};
    final dates = {for (final s in [...ss, ...ps]) '${s['id']}': '${s['date'] ?? ''}'};
    final venueNames = {for (final s in [...ss, ...ps]) '${s['id']}': '${s['venue_name'] ?? ''}'};
    final days = {...server.keys, ...phone.keys}.toList()..sort((a, b) => b.compareTo(a));

    // deleted on this phone: not to be fetched again. Once the server no longer has one, there's nothing to remember.
    final dead = await store.deletedHere();
    final deadByDay = <String, Set<String>>{};
    final forget = <String>[];
    for (final k in dead.keys) {
      final at = k.indexOf('/');
      final d = at < 0 ? k : k.substring(0, at), f = at < 0 ? '' : k.substring(at + 1);
      if ((server[d] ?? const <String>{}).contains(f) && !(phone[d] ?? const <String>{}).contains(f)) {
        deadByDay.putIfAbsent(d, () => <String>{}).add(f);
      } else {
        forget.add(k);
      }
    }
    if (forget.isNotEmpty) await store.forgetDeleted(forget);

    // same name on both sides, different track: only worth acting on for one of mine that has never been sent
    final sStats = {for (final s in ss) '${s['id']}': s['stats']}, pStats = {for (final s in ps) '${s['id']}': s['stats']};
    final sSizes = {for (final s in ss) '${s['id']}': s['sizes']};
    final clashes = <String, List<String>>{};
    for (final d in days) {
      for (final f in (phone[d] ?? const <String>{}).intersection(server[d] ?? const <String>{})) {
        final st = sStats[d], pt = pStats[d], sz = sSizes[d];
        final serverSize = sz is Map ? sz[f] : null;
        int? phoneSize;
        if (serverSize is num) {
          try {
            phoneSize = await (await store.trackFile(d, f)).length();
          } catch (_) {}
        }
        if (!_differ(serverSize, phoneSize, st is Map ? st[f] : null, pt is Map ? pt[f] : null)) continue;
        final o = await store.ownerOf(d, f);
        // Only a track with an owner record that has never been sent: once it has gone up it's flagged, so this
        // can't happen twice for the same track (the two sides reading a file differently must never make copies).
        if (o == null || o['remote'] == true || o['synced'] == true) continue;
        clashes.putIfAbsent(d, () => <String>[]).add(f);
      }
    }
    return [
      for (final d in days)
        DayCompare(
          d,
          ((phone[d] ?? <String>{}).difference(server[d] ?? <String>{})).toList()..sort(),
          ((server[d] ?? <String>{}).difference(phone[d] ?? <String>{}).difference(deadByDay[d] ?? <String>{})).toList()..sort(),
          ((phone[d] ?? <String>{}).intersection(server[d] ?? <String>{})).toList()..sort(),
          serverOwners: owners[d] ?? const {},
          serverSharing: sharing[d] ?? const {},
          serverBoats: boats[d] ?? const {},
          serverMine: mine[d] ?? const {},
          date: dates[d] ?? '',
          venueName: venueNames[d] ?? '',
          deletedHere: (deadByDay[d] ?? <String>{}).toList()..sort(),
          clashes: (clashes[d] ?? <String>[])..sort(),
          takenMs: taken,
        ),
    ];
  }

  /// Returns where the track ended up (session, file) once the server has filed it.
  Future<(String, String)> _uploadTrack(String day, String name) async {
    final f = await store.trackFile(day, name);
    final owner = await store.ownerOf(day, name);
    final req = http.MultipartRequest('POST', _u('/api/upload'))
      ..headers.addAll(_auth)
      ..files.add(http.MultipartFile.fromBytes('file', await f.readAsBytes(), filename: name));
    if (owner != null && '${owner['name'] ?? ''}'.isNotEmpty) {
      req.fields['owner_name'] = '${owner['name']}';
      if ('${owner['email'] ?? ''}'.isNotEmpty) req.fields['owner_email'] = '${owner['email']}';
      if (owner['visibility'] == 'private') req.fields['visibility'] = 'private';
      if ('${owner['boat'] ?? ''}'.isNotEmpty) req.fields['boat'] = '${owner['boat']}';
    }
    final r = await _go(req.send().then(http.Response.fromStream), timeout: const Duration(minutes: 3));
    // The server files by the track's own timestamp; if it put it somewhere else (e.g. a track with no
    // timestamp lands on "today"), move ours to match so it isn't uploaded again next time.
    try {
      final j = (jsonDecode(utf8.decode(r.bodyBytes)) as Map).cast<String, dynamic>();
      final sDay = '${j['session'] ?? day}', sFile = '${j['file'] ?? name}';
      if (sDay != day || sFile != name) {
        await store.moveTrack(day, name, sDay, sFile);
        return (sDay, sFile);
      }
    } catch (_) {}
    return (day, name);
  }

  /// Is this one of the server's tracks my own (my account's, under my name)?
  bool _mineOnServer(DayCompare c, String f) => store.ownerName.isNotEmpty && c.serverMine.contains(f) && c.serverOwners[f] == store.ownerName;

  /// The owner record for a track that came from the server: mine stays mine on every device I sign in
  /// on; anyone else's is marked remote, so it's never uploaded back as ours.
  Map<String, dynamic> _ownerFromServer(DayCompare c, String f) {
    final boat = c.serverBoats[f];
    final common = {'visibility': c.serverSharing[f] ?? 'friends', if (boat != null && boat.isNotEmpty) 'boat': boat};
    if (_mineOnServer(c, f)) {
      return {'name': store.ownerName, if (store.ownerEmail.isNotEmpty) 'email': store.ownerEmail, ...common, 'synced': true};
    }
    return {'name': c.serverOwners[f] ?? '', ...common, 'remote': true};
  }

  /// A track here that the server has had (it came from there, or we sent it): if the server no longer
  /// has it, it was deleted on another device and mustn't be sent back up.
  static bool _serverHadIt(Map<String, dynamic>? o) => o != null && (o['remote'] == true || o['synced'] == true);

  /// Tracks on both sides: note that the server has them, take back any of my own that an older version of
  /// the app filed as a mate's when it came down, and make the sharing and boat of my own agree.
  Future<void> _settleOwners(DayCompare c) async {
    for (final f in c.both) {
      if (c.clashes.contains(f)) continue; // not the same track: syncDay sorts those out
      var o = await store.ownerOf(c.day, f);
      if (o == null) continue;
      if (o['remote'] == true) {
        if (_mineOnServer(c, f)) await store.setOwner(c.day, f, _ownerFromServer(c, f));
        continue;
      }
      if (o['synced'] != true) {
        o = {...o, 'synced': true};
        await store.setOwner(c.day, f, o);
      }
      if (_mineOnServer(c, f)) await _settleSettings(c, f, o);
    }
  }

  /// One of my own tracks, on both sides: sharing (friends/private) and boat. What was changed on this phone
  /// and hasn't reached the server is sent now, and stays owed if the server doesn't take it, so it's tried on
  /// every sync until it does: a track made private here can't stay shared there. Anything else that differs
  /// was changed on my other device: the server's setting is taken.
  Future<void> _settleSettings(DayCompare c, String f, Map<String, dynamic> o) async {
    // changed here since the lists were read: the server's side of this is old news, leave it for next time
    if ((store.settingsTouched['${c.day}/$f'] ?? 0) >= c.takenMs && c.takenMs > 0) return;
    final owed = await store.dirtySettings(c.day, f);
    final pVis = o['visibility'] == 'private' ? 'private' : 'friends', sVis = c.serverSharing[f] == 'private' ? 'private' : 'friends';
    final pBoat = '${o['boat'] ?? ''}', sBoat = c.serverBoats[f] ?? '';
    final send = <String, dynamic>{};
    final mine = <String, dynamic>{...o};
    var took = false;
    if (pVis != sVis) {
      if (owed.contains('visibility')) {
        send['visibility'] = pVis;
      } else {
        mine['visibility'] = sVis;
        took = true;
      }
    }
    if (pBoat != sBoat) {
      if (owed.contains('boat')) {
        send['boat'] = pBoat;
      } else {
        if (sBoat.isEmpty) {
          mine.remove('boat');
        } else {
          mine['boat'] = sBoat;
        }
        took = true;
      }
    }
    if (took) await store.setOwner(c.day, f, mine);
    if (send.isNotEmpty) {
      try {
        await setTrack(c.day, f, send);
      } on SyncException catch (e) {
        if (e.status < 400 || e.signedOut) rethrow; // no answer at all, or signed out: the whole sync stops
        return; // the server said no to this one: still owed, tried again next sync; the rest carry on
      }
    }
    if (owed.isNotEmpty) await store.clearDirty(c.day, f); // sent, or already the same there
  }

  /// Tracks deleted on this phone that the server still has. A friend's is simply never fetched again. My own
  /// is deleted from the server too (the delete at the time didn't get through), and tried again every sync
  /// until it has gone.
  Future<void> _retryDeletes(DayCompare c) async {
    if (c.deletedHere.isEmpty) return;
    final dead = await store.deletedHere();
    for (final f in c.deletedHere) {
      final key = '${c.day}/$f';
      if (dead[key]?['mine'] != true || !_mineOnServer(c, f)) continue;
      try {
        await deleteTrack(c.day, f);
        await store.forgetDeleted([key]);
      } on SyncException catch (e) {
        if (e.status < 400 || e.signedOut) rethrow;
        if (e.status == 404) await store.forgetDeleted([key]); // already gone
      }
    }
  }

  /// Sync without being asked: every day whose tracks differ, both ways. A course that differs on both
  /// sides is left alone (conflictDays) for the Sync page to ask about.
  Future<SyncReport> syncNew({void Function(String)? progress}) async {
    final total = SyncReport();
    for (final c in await compare()) {
      var need = c.serverOnly.isNotEmpty || c.clashes.isNotEmpty;
      for (final f in c.phoneOnly) {
        if (need) break;
        need = !_serverHadIt(await store.ownerOf(c.day, f));
      }
      if (!need) {
        await _retryDeletes(c);
        await _settleOwners(c);
        continue;
      }
      final r = await syncDay(c, progress: progress);
      total.up += r.up;
      total.down += r.down;
      total.changed.addAll(r.changed);
      if (r.conflicts.isNotEmpty) total.conflictDays.add(c.day);
    }
    return total;
  }

  Future<Uint8List> _downloadTrack(String day, String name) async =>
      (await _go(http.get(_u('/api/sessions/${Uri.encodeComponent(day)}/${Uri.encodeComponent(name)}'), headers: _auth), timeout: const Duration(minutes: 3))).bodyBytes;

  /// Sync one day. [resolve] picks a side for a course that differs: {'races': 'phone'|'server', 'meta': ...}.
  Future<SyncReport> syncDay(DayCompare c, {Map<String, String> resolve = const {}, void Function(String)? progress}) async {
    final day = c.day;
    final rep = SyncReport();

    // ---- tracks
    await _retryDeletes(c);
    Future<(String, String)> sendUp(String f) async {
      progress?.call('Uploading $f');
      final began = DateTime.now().millisecondsSinceEpoch;
      final (uDay, uFile) = await _uploadTrack(day, f);
      final uo = await store.ownerOf(uDay, uFile);
      if (uo != null) await store.setOwner(uDay, uFile, {...uo, 'synced': true});
      // its sharing and boat went up with it (unless they were changed while it was on its way)
      if ((store.settingsTouched['$day/$f'] ?? 0) < began) await store.clearDirty(uDay, uFile);
      rep.up++;
      return (uDay, uFile);
    }

    Future<void> bringDown(String f) async {
      progress?.call('Downloading $f');
      if (await store.putTrack(day, f, await _downloadTrack(day, f))) {
        rep.down++;
        await store.setOwner(day, f, _ownerFromServer(c, f));
      }
    }

    // two different tracks under one name: mine goes up (the server files it under a free name and ours is
    // renamed to match), then the one the server already had comes down under the name they shared
    for (final f in c.clashes) {
      final (uDay, uFile) = await sendUp(f);
      if (uDay != day || uFile != f) await bringDown(f);
    }
    var gone = 0;
    for (final f in c.phoneOnly) {
      final o = await store.ownerOf(day, f);
      if (o != null && o['remote'] == true) continue; // a friend's track we downloaded: theirs to manage, not ours to re-upload
      if (_serverHadIt(o)) {
        gone++; // deleted from the server on another device: don't bring it back
        continue;
      }
      await sendUp(f);
    }
    if (gone > 0) rep.changed.add('$gone no longer on the server (deleted on another device), kept here');
    await _settleOwners(c);
    for (final f in c.serverOnly) {
      await bringDown(f);
    }

    progress?.call('Names and course');
    // ---- crew: three ways, against the names as they stood after this day's last sync. A name this device
    // hasn't touched since takes the server's (changed, or removed, on another device); one it has changed is
    // sent. With no earlier sync to go by, the two are merged and the phone's wins a clash, once.
    final sj = await _getJson('/api/sessions/$day/crew');
    final sCrew = sj is Map ? sj.map((k, v) => MapEntry('$k', v)) : <String, dynamic>{};
    final pCrew = await store.getCrew(day);
    final was = await store.crewBase(day);
    final merged = <String, dynamic>{};
    for (final k in {...sCrew.keys, ...pCrew.keys, ...?was?.keys}) {
      final p = pCrew[k], s = sCrew[k], b = was?[k];
      final v = jsonEq(p, s) || !jsonEq(p, b) ? p : s;
      if (v != null) merged[k] = v;
    }
    if (!jsonEq(merged, sCrew)) {
      await _putJson('/api/sessions/$day/crew', merged);
      rep.changed.add('names sent to server');
    }
    if (!jsonEq(merged, pCrew)) {
      await store.putRaw(day, 'crew', merged);
      rep.changed.add('names updated on phone');
    }
    if (was == null || !jsonEq(merged, was)) await store.setCrewBase(day, merged);

    // ---- races and course
    for (final what in ['races', 'meta']) {
      final label = what == 'races' ? 'races' : 'course';
      final s = await _getJson('/api/sessions/$day/$what');
      final p = what == 'races' ? await store.getRaces(day) : await store.getMeta(day);
      final sEmpty = what == 'races' ? (s is! List || s.isEmpty) : (s is! Map || _metaEmpty(s));
      final pEmpty = what == 'races' ? (p as List).isEmpty : _metaEmpty(p as Map);
      if (jsonEq(s, p) || (sEmpty && pEmpty)) continue;
      final pick = resolve[what] ?? (sEmpty ? 'phone' : pEmpty ? 'server' : null);
      if (pick == 'phone') {
        final clean = await _putJson('/api/sessions/$day/$what', p);
        if (clean != null) await store.putRaw(day, what, clean);
        rep.changed.add('$label sent to server');
      } else if (pick == 'server') {
        await store.putRaw(day, what, s ?? (what == 'races' ? <Object>[] : <String, Object>{}));
        rep.changed.add('$label copied to phone');
      } else {
        rep.conflicts.add(what);
      }
    }
    return rep;
  }
}
