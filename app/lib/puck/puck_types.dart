// The plain-Dart pieces of talking to a puck (no Bluetooth plugin in here), so pulling tracks can be tested
// against a pretend puck. puck_ble.dart exports these: screens keep importing that.
import 'dart:typed_data';

class PuckException implements Exception {
  final String message;
  const PuckException(this.message);
  @override
  String toString() => message;
}

/// A track on the puck, from "tracks".
class PuckTrack {
  final String name;
  final int bytes;
  final bool open; // still being recorded: can't be pulled yet
  const PuckTrack(this.name, this.bytes, this.open);
}

/// One track's bytes as they arrive. The caller keeps it, so a pull cut off by a dropped link carries on from
/// where it stopped the next time the puck is in reach instead of starting that track again.
class TrackBuffer {
  final _b = BytesBuilder(copy: true);
  int get length => _b.length;
  void add(List<int> bytes) => _b.add(bytes);
  Uint8List bytes() => _b.toBytes();
  void clear() => _b.clear();
}

/// What pulling tracks needs from a connected puck ([PuckBle] is the real one).
abstract class TrackSource {
  int get puck;

  /// Still connected? (a failed track with the link up is that track's problem, not the link's)
  bool get isConnected;
  Future<List<PuckTrack>> tracks();
  Future<Uint8List> getTrack(PuckTrack t, {TrackBuffer? into, void Function(int got, int total)? progress});

  /// CRC-32 of the whole track as the puck holds it, without sending it. Null if the puck can't say.
  Future<int?> crcOf(PuckTrack t);

  /// The puck can delete it: the phone has it safely.
  Future<void> done(String name);
}
