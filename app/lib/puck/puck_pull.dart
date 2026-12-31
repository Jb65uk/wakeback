// Getting the tracks off a puck: over Bluetooth, decoded on the phone, into this phone's sessions, then deleted
// from the puck once they're safely here. Used by the puck screen ("Get its tracks") and by the background
// watcher that does it by itself when a puck of yours is awake nearby with tracks waiting.
import 'dart:typed_data';

import '../dock/store.dart';
import 'puck_types.dart';
import 'wbt.dart';

class PullReport {
  final int tracks, points;
  final List<String> problems;

  /// Files still on the puck that the app can't read (already reported once; not fetched again).
  final int left;
  const PullReport(this.tracks, this.points, this.problems, {this.left = 0});
  bool get ok => problems.isEmpty;

  String get sentence => tracks == 0
      ? (problems.isNotEmpty
          ? problems.first
          : left > 0
              ? 'Nothing new on the puck ($left file${left == 1 ? '' : 's'} on it can\'t be read).'
              : 'Nothing new on the puck.')
      : '$tracks track${tracks == 1 ? '' : 's'} came over${problems.isEmpty ? '.' : '; ${problems.first}'}';
}

class PuckPull {
  /// Tracks that were cut off part-way (the puck went out of reach), by puck/name/size: the next pull carries on
  /// from where each stopped. Held while the app is running.
  static final _partial = <String, TrackBuffer>{};

  /// How many pulls in a row a track has failed to come over with the link still up, by puck/name/size.
  static final _fails = <String, int>{};

  /// Where a real puck's tracks belong whatever the app is showing (the app sets this to its real store, so a
  /// pull made while the demo is on doesn't land in the demo's throw-away data). Null: the store passed to [all].
  static DockStore Function()? realStore;

  /// Pull every finished track from a connected, authenticated puck into [store]. [onStep] gets a line to show
  /// as it goes; [progress] gets 0..1 across all the tracks. Each track is deleted from the puck only after it's
  /// been written here. A track that's still being recorded is left alone.
  ///
  /// One track going wrong doesn't stop the rest. An empty file is cleared off the puck. A file the app can't
  /// read at all stays on the puck, is said once, and isn't fetched again. A track that only decodes part-way is
  /// saved as far as it goes, with the puck's own file kept on the phone too. One that's already here (the puck
  /// didn't delete it last time) is just deleted from the puck, not filed twice.
  static Future<PullReport> all(TrackSource b, DockStore store, {void Function(String)? onStep, void Function(double)? progress}) async {
    final into = realStore?.call() ?? store;
    final list = (await b.tracks()).where((t) => !t.open).toList();
    String keyOf(PuckTrack t) => '${b.puck}/${t.name}/${t.bytes}';
    final here = {for (final t in list) keyOf(t)};
    bool gone(String k) => k.startsWith('${b.puck}/') && !here.contains(k); // gone from the puck since
    _partial.removeWhere((k, _) => gone(k));
    _fails.removeWhere((k, _) => gone(k));
    final ledger = await _Ledger.load(into);
    ledger.forget(gone);
    if (list.isEmpty) {
      await ledger.save();
      return const PullReport(0, 0, []);
    }
    final totalBytes = list.fold<int>(0, (s, t) => s + t.bytes);
    var doneBytes = 0, tracks = 0, points = 0, left = 0, failed = 0;
    final problems = <String>[];
    void at(int bytes) {
      if (totalBytes > 0) progress?.call(bytes / totalBytes);
    }

    // "done", quietly: true if the link is still there afterwards
    Future<bool> clear(PuckTrack t, {String? whyHere}) async {
      try {
        await b.done(t.name);
      } on PuckException catch (e) {
        if (whyHere != null) problems.add('${t.name} $whyHere but the puck wouldn\'t delete it: ${e.message}');
      }
      return b.isConnected;
    }

    for (final t in list) {
      final key = keyOf(t);
      // nothing in it (not even the 8-byte header): there's no sail to lose, clear it off the puck
      if (t.bytes < 8) {
        onStep?.call('${t.name} is empty: clearing it off the puck.');
        if (!await clear(t)) break;
        continue;
      }
      // the app couldn't read this one last time: it stays on the puck, and isn't fetched over and over
      if (ledger.bad.contains(key)) {
        left++;
        doneBytes += t.bytes;
        continue;
      }
      // it came over before but the puck didn't delete it: if it's still the same file, just delete it
      final had = ledger.pulled[key];
      if (had != null) {
        int? onPuck;
        try {
          onPuck = await b.crcOf(t);
        } on PuckException catch (e) {
          problems.add(e.message);
          break; // the link has gone
        }
        if (onPuck == had) {
          doneBytes += t.bytes;
          if (!await clear(t)) break;
          continue;
        }
      }
      onStep?.call('Getting ${t.name} (${(t.bytes / 1024).round()} KB)…');
      Uint8List raw;
      final buf = _partial.putIfAbsent(key, TrackBuffer.new);
      try {
        raw = await b.getTrack(t, into: buf, progress: (got, total) => at(doneBytes + got));
        _partial.remove(key);
        _fails.remove(key);
      } on PuckException catch (e) {
        final pct = t.bytes > 0 ? (100 * buf.length / t.bytes).floor() : 0;
        if (!b.isConnected) {
          problems.add(pct > 0 ? '${e.message} ($pct% of ${t.name} is here; it carries on from there next time.)' : e.message);
          break; // the link is the problem: don't grind through the rest
        }
        // the link is fine, this track isn't: the others still come over
        final n = (_fails[key] ?? 0) + 1;
        _fails[key] = n;
        if (n >= 3) {
          // three pulls running: stop asking for it (it stays on the puck)
          ledger.bad.add(key);
          _partial.remove(key);
          left++;
          problems.add('${t.name} won\'t come off the puck (${e.message}) It\'s left on the puck; the rest still come over.');
        } else {
          problems.add('${t.name}: ${e.message}');
        }
        doneBytes += t.bytes;
        if (++failed >= 2) break; // two in one go: more likely the link after all
        continue;
      }
      doneBytes += t.bytes;
      at(doneBytes);
      final crc = Crc32.of(raw);
      if (had != null && had == crc) {
        // (a puck that can't say a track's CRC without sending it: same file as last time after all)
        if (!await clear(t)) break;
        continue;
      }
      var kept = false; // is everything the puck holds for this track safely on the phone?
      try {
        final w = Wbt.decode(raw);
        if (w == null) {
          if (_looksLikeCsv(t.name, raw)) {
            // not a .wbt: an old CSV track from before the compact format, take it as it is
            final res = await _keep(into, t.name, raw, b.puck);
            if (res['same'] != true) tracks++;
            kept = true;
          } else {
            ledger.bad.add(key);
            left++;
            problems.add('${t.name} isn\'t a track the app can read. It\'s left on the puck; the rest still come over.');
          }
        } else {
          if (!w.complete) {
            // it stopped decoding before the end: keep the puck's own file as well, so nothing is lost
            await into.keepRaw(_withPuck(t.name, b.puck), raw);
            final over = w.length - w.consumed;
            // a record cut short by the power going is normal (under one record left); more than that isn't
            if (over >= 25) {
              problems.add('${t.name}: the last $over bytes couldn\'t be read. What could is in your sessions, and the puck\'s own file is kept on the phone.');
            }
          }
          if (w.points < 10) {
            onStep?.call('${t.name} is too short to be a sail, binning it.');
          } else {
            final res = await _keep(into, _csvName(t.name), w.csv, b.puck);
            if (res['same'] != true) {
              tracks++;
              points += w.points;
            }
          }
          kept = true;
        }
      } catch (e) {
        // the phone couldn't file it (storage full, an odd name): it stays on the puck for next time
        problems.add('Couldn\'t save ${t.name} on the phone ($e). It\'s still on the puck.');
      }
      if (!kept) continue;
      // remembered before the puck is told, so if "done" doesn't get through it isn't filed a second time
      ledger.pulled[key] = crc;
      await ledger.save();
      if (!await clear(t, whyHere: 'is here')) break;
    }
    await ledger.save();
    progress?.call(1);
    return PullReport(tracks, points, problems, left: left);
  }

  static String _csvName(String n) => n.endsWith('.wbt') ? '${n.substring(0, n.length - 4)}.csv' : n;

  static String _withPuck(String name, int puck) => name.toLowerCase().startsWith('puck$puck') ? name : 'puck${puck}_$name';

  /// An old CSV track (firmware from before .wbt)? By its name, or by starting with the puck's CSV heading.
  static bool _looksLikeCsv(String name, Uint8List raw) {
    if (name.toLowerCase().endsWith('.csv')) return true;
    const head = 't_ms,'; // Wbt.csvHead starts like this
    if (raw.length < head.length) return false;
    for (var i = 0; i < head.length; i++) {
      if (raw[i] != head.codeUnitAt(i)) return false;
    }
    return true;
  }

  /// File a track in the phone's sessions (unless these exact bytes are already there).
  static Future<Map<String, dynamic>> _keep(DockStore store, String name, Uint8List bytes, int puck) {
    final n = name.toLowerCase().endsWith('.csv') ? name : '$name.csv'; // an old CSV track under an odd name
    return store.upload(n, bytes, puck: 'puck$puck', skipSame: true);
  }
}

/// What this phone remembers between pulls (puck_ledger.json in the store), by puck/name/size:
///   pulled  the CRC-32 of a track that's been filed here, until the puck has deleted it
///   bad     a file the app couldn't read or fetch, left on the puck
/// Entries go once the puck no longer lists the file.
class _Ledger {
  final DockStore store;
  final Map<String, int> pulled;
  final Set<String> bad;
  String _was;
  _Ledger(this.store, this.pulled, this.bad) : _was = '';

  static Future<_Ledger> load(DockStore store) async {
    final j = await store.puckLedger();
    final p = j['pulled'], b = j['bad'];
    final l = _Ledger(
      store,
      {if (p is Map) for (final e in p.entries) if (e.value is num) '${e.key}': (e.value as num).toInt()},
      {if (b is List) for (final k in b) '$k'},
    );
    l._was = l._sig();
    return l;
  }

  String _sig() => '${(pulled.entries.map((e) => '${e.key}=${e.value}').toList()..sort()).join(';')}|${(bad.toList()..sort()).join(';')}';

  void forget(bool Function(String key) gone) {
    pulled.removeWhere((k, _) => gone(k));
    bad.removeWhere(gone);
  }

  /// Written only when something changed. A failure to write is not worth failing a pull for.
  Future<void> save() async {
    final now = _sig();
    if (now == _was) return;
    try {
      await store.savePuckLedger({'pulled': pulled, 'bad': bad.toList()..sort()});
      _was = now;
    } catch (_) {}
  }
}
