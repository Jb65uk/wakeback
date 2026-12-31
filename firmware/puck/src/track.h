// The compact track format (.wbt): about four times smaller than a CSV of the same points, so the same flash holds
// four times the sailing. The puck only ever writes it; the app pulls the raw file over Bluetooth and decodes it
// (app/lib/puck/wbt.dart is the reader: keep the two in step).
//
// Layout, all little-endian: an 8-byte header "WBT1" + puck number (u8) + 3 spare, then records:
//   key    0x01 + 24 bytes   t_ms u64, lat i32, lon i32 (1e-7 deg), sog u16 (0.01 kn), cog u16 (0.1 deg),
//                            heel i16, pitch i16 (0.1 deg): the absolute values
//   delta  0x02 + 12 bytes   dt u16 (ms), dlat i16, dlon i16 (1e-7 deg), sog u16 (0.01 kn), cog u16 (0.1 deg),
//                            heel i8, pitch i8 (0.5 deg steps, clamped to +/-63.5)
// The first record is a key, and so is every 65th after it (KEY_EVERY deltas between keys) and any point a delta
// can't hold (a jump of more than 32767 either way, a gap of 65.5 s or more). About 13 bytes a point.
#pragma once
#include <Arduino.h>

static const uint8_t WBT_KEY = 0x01, WBT_DELTA = 0x02;
static const int KEY_EVERY = 64;

struct TrackPoint { uint64_t tMs; int32_t lat, lon; float sogKn, cogDeg, heel, pitch; };

// ---- writing ----
struct TrackWriter {
  bool have = false; int sinceKey = 0;
  uint64_t tMs = 0; int32_t lat = 0, lon = 0;
  void reset() { have = false; sinceKey = 0; }
  static void put16(uint8_t *b, int v) { b[0] = v & 0xFF; b[1] = (v >> 8) & 0xFF; }
  static void put32(uint8_t *b, int32_t v) { for (int i = 0; i < 4; i++) b[i] = (v >> (8 * i)) & 0xFF; }
  static void put64(uint8_t *b, uint64_t v) { for (int i = 0; i < 8; i++) b[i] = (v >> (8 * i)) & 0xFF; }
  static uint8_t clamp8(float v) { int i = lroundf(v * 2); if (i > 127) i = 127; if (i < -127) i = -127; return (uint8_t)(int8_t)i; }

  // encode one point into buf (≤ 25 bytes); returns the length
  int encode(const TrackPoint &p, uint8_t *buf) {
    const int64_t dt = (int64_t)p.tMs - (int64_t)tMs, dlat = (int64_t)p.lat - lat, dlon = (int64_t)p.lon - lon;
    const bool fits = have && sinceKey < KEY_EVERY && dt >= 0 && dt < 65536 && dlat > -32768 && dlat < 32768 && dlon > -32768 && dlon < 32768;
    tMs = p.tMs; lat = p.lat; lon = p.lon; have = true;
    const uint16_t sog = (uint16_t)constrain(lroundf(p.sogKn * 100), 0, 65535), cog = (uint16_t)(lroundf(fmodf(p.cogDeg + 360, 360) * 10) % 3600);
    if (fits) {
      sinceKey++;
      buf[0] = WBT_DELTA; put16(buf + 1, (int)dt); put16(buf + 3, (int)dlat); put16(buf + 5, (int)dlon);
      put16(buf + 7, sog); put16(buf + 9, cog); buf[11] = clamp8(p.heel); buf[12] = clamp8(p.pitch);
      return 13;
    }
    sinceKey = 0;
    buf[0] = WBT_KEY; put64(buf + 1, p.tMs); put32(buf + 9, p.lat); put32(buf + 13, p.lon);
    put16(buf + 17, sog); put16(buf + 19, cog);
    put16(buf + 21, (int)constrain(lroundf(p.heel * 10), -32768, 32767)); put16(buf + 23, (int)constrain(lroundf(p.pitch * 10), -32768, 32767));
    return 25;
  }
};

static void wbtHeader(uint8_t *b, int puck) { memcpy(b, "WBT1", 4); b[4] = (uint8_t)puck; b[5] = b[6] = b[7] = 0; }
