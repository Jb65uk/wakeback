// The pure-Dart half of talking to a puck: the compact track format, the CRC the puck checks tracks with,
// the lock that keeps one thing at a time on the phone's Bluetooth, and pulling tracks from a (pretend) puck.
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:wakeback/dock/store.dart';
import 'package:wakeback/puck/puck_link.dart';
import 'package:wakeback/puck/puck_pull.dart';
import 'package:wakeback/puck/puck_types.dart';
import 'package:wakeback/puck/wbt.dart';

/// A puck with these files on it, as far as pulling tracks can tell.
class FakePuck implements TrackSource {
  @override
  final int puck;
  FakePuck(this.puck);

  final files = <String, Uint8List>{};
  final gets = <String>[]; // every track that was actually sent over
  final refuseDone = <String>{}; // "done" doesn't get through for these
  bool canCrc = true; // false = firmware from before "crc"

  @override
  bool isConnected = true;

  @override
  Future<List<PuckTrack>> tracks() async => [for (final e in files.entries) PuckTrack(e.key, e.value.length, false)];

  @override
  Future<Uint8List> getTrack(PuckTrack t, {TrackBuffer? into, void Function(int got, int total)? progress}) async {
    gets.add(t.name);
    return files[t.name]!;
  }

  @override
  Future<int?> crcOf(PuckTrack t) async => canCrc ? Crc32.of(files[t.name]!) : null;

  @override
  Future<void> done(String name) async {
    if (refuseDone.contains(name)) throw const PuckException('The puck didn\'t answer.');
    files.remove(name);
  }
}

/// A well-formed .wbt of [n] points on the Marine Lake from 2026-09-20 10:30 UTC, one a second.
Uint8List wbtTrack(int puck, int n) {
  const t0 = 1789900200000;
  final b = BytesBuilder();
  b.add([0x57, 0x42, 0x54, 0x31, puck, 0, 0, 0]);
  final k = ByteData(25);
  k.setUint8(0, 1);
  k.setUint32(1, t0 % 4294967296, Endian.little);
  k.setUint32(5, t0 ~/ 4294967296, Endian.little);
  k.setInt32(9, 536510000, Endian.little);
  k.setInt32(13, -30110000, Endian.little);
  k.setUint16(17, 400, Endian.little);
  k.setUint16(19, 900, Endian.little);
  k.setInt16(21, 50, Endian.little);
  k.setInt16(23, 0, Endian.little);
  b.add(k.buffer.asUint8List());
  for (var i = 1; i < n; i++) {
    final r = ByteData(13);
    r.setUint8(0, 2);
    r.setUint16(1, 1000, Endian.little);
    r.setInt16(3, 10, Endian.little);
    r.setInt16(5, 100, Endian.little);
    r.setUint16(7, 410, Endian.little);
    r.setUint16(9, 900, Endian.little);
    r.setInt8(11, 10);
    r.setInt8(12, 0);
    b.add(r.buffer.asUint8List());
  }
  return b.toBytes();
}

Future<(Directory, DockStore)> tempStore() async {
  final dir = await Directory.systemTemp.createTemp('wakeback_puck');
  final store = DockStore(dir);
  await store.init();
  store.ownerName = 'James';
  return (dir, store);
}

void main() {
  // A track as firmware/puck/src/track.h writes it: header (puck 7), one key record, one delta, then a
  // record cut short (the puck lost power mid-write).
  final wbt = Uint8List.fromList([87, 66, 84, 49, 7, 0, 0, 0, 1, 0, 8, 136, 31, 154, 1, 0, 0, 32, 87, 250, 31, 224, 181, 52, 254, 169, 1, 155, 10, 133, 255, 15, 0, 2, 200, 0, 15, 0, 234, 255, 175, 1, 160, 10, 231, 3, 2, 1, 2, 3, 4, 5]);

  test('a .wbt track decodes to the CSV the dock writes', () {
    expect(Wbt.isWbt(wbt), isTrue);
    expect(Wbt.puckOf(wbt), 7);
    expect(Wbt.points(wbt), 2);
    expect(
      utf8.decode(Wbt.toCsv(wbt)!),
      't_ms,lat,lon,sog_kn,hdg,heel,pitch\n'
      '1761465600000,53.6500000,-3.0100000,4.25,272,-12.3,1.5\n'
      '1761465600200,53.6500015,-3.0100022,4.31,272,-12.5,1.5\n',
    );
    // the decoder says it stopped before the end (the record cut short), so the caller can keep the raw file
    final w = Wbt.decode(wbt)!;
    expect(w.points, 2);
    expect(w.complete, isFalse);
    expect(w.consumed, 8 + 25 + 13);
    expect(w.length, wbt.length);
  });

  test('a whole .wbt decodes completely; one with rubbish part-way says where it stopped', () {
    final good = wbtTrack(5, 40);
    expect(good.length, 8 + 25 + 39 * 13);
    final all = Wbt.decode(good)!;
    expect(all.points, 40);
    expect(all.complete, isTrue);
    expect(utf8.decode(all.csv).split('\n')[1], '1789900200000,53.6510000,-3.0110000,4.00,90,5.0,0.0');
    final bad = Uint8List.fromList([...good, 0x7F, ...List.filled(60, 0x55)]); // no such record type, then more
    final part = Wbt.decode(bad)!;
    expect(part.points, 40);
    expect(part.complete, isFalse);
    expect(part.consumed, good.length);
    expect(part.csv, all.csv);
    expect(Wbt.decode(Uint8List(0)), isNull);
    expect(Wbt.decode(Uint8List.fromList([0x57, 0x42, 0x54])), isNull);
  });

  test('pull: an empty or unreadable file on the puck doesn\'t stop the rest coming over', () async {
    final (dir, store) = await tempStore();
    final p = FakePuck(3);
    p.files['puck3_empty.wbt'] = Uint8List(0);
    p.files['puck3_stub.wbt'] = Uint8List.fromList([0x57, 0x42, 0x54]); // shorter than the header
    p.files['puck3_junk.wbt'] = Uint8List.fromList(List.filled(64, 0xAA));
    p.files['puck3_20260920_103000.wbt'] = wbtTrack(3, 60);
    final r = await PuckPull.all(p, store);
    expect(r.tracks, 1);
    expect(r.points, 60);
    expect(r.left, 1);
    expect(r.problems, hasLength(1)); // said once
    expect(r.problems.single, contains('puck3_junk.wbt'));
    // the empties are cleared off the puck, the sail is deleted now it's here, the unreadable one stays put
    expect(p.files.keys.toList(), ['puck3_junk.wbt']);
    expect((await store.sessions()).single['files'], ['puck3_20260920_103000.csv']);

    // next time: the unreadable one isn't fetched again and isn't complained about again
    p.gets.clear();
    final again = await PuckPull.all(p, store);
    expect(p.gets, isEmpty);
    expect(again.ok, isTrue);
    expect(again.tracks, 0);
    expect(again.left, 1);
    expect(again.sentence, contains('can\'t be read'));
    expect(p.files.keys.toList(), ['puck3_junk.wbt']);
    await dir.delete(recursive: true);
  });

  test('pull: a track the puck didn\'t delete isn\'t filed twice', () async {
    final (dir, store) = await tempStore();
    final p = FakePuck(4);
    const name = 'puck4_20260920_103000.wbt';
    p.files[name] = wbtTrack(4, 60);
    p.refuseDone.add(name);
    final r = await PuckPull.all(p, store);
    expect(r.tracks, 1);
    expect(r.ok, isFalse); // it's here, but still on the puck
    expect(p.files.keys.toList(), [name]);

    // next pull: recognised by its CRC without being sent again, and just deleted from the puck
    p.refuseDone.clear();
    p.gets.clear();
    final again = await PuckPull.all(p, store);
    expect(again.tracks, 0);
    expect(again.ok, isTrue);
    expect(p.gets, isEmpty);
    expect(p.files, isEmpty);
    expect((await store.sessions()).single['files'], ['puck4_20260920_103000.csv']);

    // a puck that can't give a CRC and a phone that has forgotten the pull: it comes over again, but the
    // identical track already in the session is spotted, so there's no puck4_…-2.csv
    p.files[name] = wbtTrack(4, 60);
    p.canCrc = false;
    await store.savePuckLedger({});
    final third = await PuckPull.all(p, store);
    expect(p.gets, [name]);
    expect(third.tracks, 0);
    expect(third.ok, isTrue);
    expect(p.files, isEmpty);
    expect((await store.sessions()).single['files'], ['puck4_20260920_103000.csv']);
    await dir.delete(recursive: true);
  });

  test('pull: a track that only decodes part-way is saved as far as it goes, and the puck\'s own file is kept', () async {
    final (dir, store) = await tempStore();
    final p = FakePuck(5);
    final raw = Uint8List.fromList([...wbtTrack(5, 40), 0x7F, ...List.filled(60, 0x55)]);
    p.files['puck5_20260920_103000.wbt'] = raw;
    final r = await PuckPull.all(p, store);
    expect(r.tracks, 1);
    expect(r.points, 40);
    expect(r.problems.single, contains('couldn\'t be read'));
    expect(p.files, isEmpty); // safe to delete from the puck: the phone has every byte
    expect(await File('${dir.path}/raw/puck5_20260920_103000.wbt').readAsBytes(), raw);
    // the raw file is not a session: the viewer lists only the decoded track
    expect((await store.sessions()).single['files'], ['puck5_20260920_103000.csv']);
    await dir.delete(recursive: true);
  });

  test('something that is not a .wbt is left alone', () {
    final csv = Uint8List.fromList(utf8.encode('t_ms,lat,lon\n1,2,3\n'));
    expect(Wbt.isWbt(csv), isFalse);
    expect(Wbt.toCsv(csv), isNull);
    expect(Wbt.points(csv), 0);
  });

  test('CRC-32 matches the standard one, whole or in pieces', () {
    final all = utf8.encode('123456789');
    expect(Crc32.of(all), 0xCBF43926);
    expect(Crc32.of(all.sublist(4), Crc32.of(all.sublist(0, 4))), 0xCBF43926);
    expect(Crc32.of(const []), 0);
  });

  test('the Bluetooth link goes to one holder at a time, in the order asked', () async {
    final link = PuckLink();
    final order = <String>[];
    final first = await link.acquire();
    expect(link.isHeld, isTrue);
    expect(link.tryAcquire(), isNull);

    final second = link.acquire().then((release) {
      order.add('second');
      return release;
    });
    await Future<void>.delayed(Duration.zero);
    expect(order, isEmpty); // still waiting

    order.add('first done');
    first();
    first(); // letting go twice is harmless
    final releaseSecond = await second;
    expect(order, ['first done', 'second']);
    expect(link.isHeld, isTrue);

    releaseSecond();
    expect(link.isHeld, isFalse);
    final third = link.tryAcquire();
    expect(third, isNotNull);
    third!();
    expect(link.isHeld, isFalse);
  });
}
