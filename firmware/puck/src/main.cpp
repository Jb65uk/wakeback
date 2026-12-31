// WakeBack puck firmware
// ----------------------
// The puck records a sail by itself (GPS at 5 Hz while moving, heel and pitch from the IMU) into flash. Everything
// else goes over Bluetooth LE to the WakeBack app on the owner's phone (src/ble.h): setup, calibration, live
// numbers, the tracks, firmware updates. There is no WiFi in the puck.
//
// Wiring (XIAO ESP32S3 on the carrier board, hardware/carrier/README.md):
//   GPS  (BE-880)   VCC 3V3, GND, GPS TX -> D7 (GPIO44), GPS RX -> D6 (GPIO43)
//   IMU  (BNO085)   VIN 3V3, GND, SDA -> D4 (GPIO5), SCL -> D5 (GPIO6)
//   LED             D3 (GPIO4) -> 330R -> LED -> GND
//   Battery sense   TP4056 OUT+ -> 100k -> A0 (GPIO1) -> 100k -> GND
//   Pad sense       Qi 5V       -> 100k -> A1 (GPIO2) -> 100k -> GND
//   Push button     D2 (GPIO3) -> switch -> GND
//   Ring LED        D9 (GPIO8) -> 100R -> ring LED+ ; ring LED- -> GND   (only if the button has one)
//
// The button and the LED patterns are in README.md (the one place they're written down).
//
// Battery (1200 mAh in the mk1) comes first after "never miss a sail": the CPU runs at 80 MHz, the GPS only as fast as
// the track is logged, and when the puck has been left alone it rests (GPS in standby, IMU down to its accelerometer)
// until it tilts. See "resting" below.
//
// Serial monitor at 115200: type h for the few commands that are handy on the bench (q pauses the status line).

#include <Arduino.h>
#include <Wire.h>
#include <LittleFS.h>
#include <Preferences.h>
#include <Update.h>
#include <SparkFun_u-blox_GNSS_v3.h>
#include <Adafruit_BNO08x.h>
#include <esp_sleep.h>
#include <esp_ota_ops.h>
#include <esp_rom_crc.h>
#include <esp_task_wdt.h>
#include <driver/rtc_io.h>
#include "track.h"

#ifndef WB_FW_VERSION
#define WB_FW_VERSION "dev"
#endif
static const char *FW = WB_FW_VERSION;

// Arduino-ESP32 confirms a freshly flashed image as good before setup() runs unless this says otherwise. We want
// the probation to really happen (a build that boots but can't talk to the app should roll back), so hold it off.
// The rule (bleAuthed, otaProbationAtSleep):
//   - a phone gets through over Bluetooth (authenticates; or, on a puck with no key, runs a command): confirmed.
//   - it crashes or the watchdog bites before that: the bootloader goes back to the old firmware by itself.
//   - it goes to sleep before that: an image can't stay on probation through deep sleep (the bootloader would take
//     the old one back on the next wake), so it is settled there. Nobody tried to connect, Bluetooth is up and
//     advertising, a sensor is alive and it has run a couple of minutes: confirmed, because "no phone came near"
//     is no reason to undo an update. A phone did connect but never got through: left on probation, so the next
//     wake is back on the old firmware.
// Whichever way it goes the puck ends up on firmware that boots: there is nothing here that can loop.
extern "C" bool verifyRollbackLater() { return true; }

// ---------- pins ----------
static const int PIN_GPS_RX = 44, PIN_GPS_TX = 43;
static const int PIN_SDA = 5, PIN_SCL = 6;
static const int PIN_LED = 4, PIN_RING = 8;
static const int PIN_BATT = 1, PIN_PAD = 2;
static const int PIN_BTN = 3;

// ---------- timing and thresholds ----------
static const uint32_t HOLD_SLEEP_MS = 2000, HOLD_PAIR_MS = 6000, WAKE_HOLD_MS = 300;
// sleep after this long still off the pad (S.sleepMin, default 30, from the app)
static const uint32_t PAIR_WINDOW_MS = 10UL * 60 * 1000;     // after the 6 s hold, an app may hand over a key for this long
static const float    STILL_KN = 0.5f;                       // below this the boat counts as still
static const uint32_t PAD_HOLD_MS = 2UL * 60 * 60 * 1000;    // still "on the pad" this long after the Qi 5 V drops (full battery, pad in standby)
static const uint32_t PAD_HOLD_NO_IMU_MS = 10UL * 60 * 1000; // ...or this long if there's no IMU to tell us it was picked up
static const float    PAD_TILT_DEG = 8.0f;                   // tilted this much from how it lay on the pad = picked up
static const uint32_t STILL_FOR_MS = 20000;                  // still this long = "at rest", the start point is remembered
static const float    START_M = 30;                          // moved this far from rest = sailing, start recording
static const uint32_t START_MOVING_MS = 5000;                // ...and been above STILL_KN for this long: indoor GPS wander moves 30 m but never holds a speed
// Switched on while launching there is no rest point to move off from. Then a boat clearly under way starts a track
// anyway: a clean fix (indoor fixes aren't), this speed held for half a minute with no more than a 2 s break, and
// this far from where that run began, all inside two minutes.
static const float    LAUNCH_KN = 1.0f, LAUNCH_HACC_M = 5, LAUNCH_M = 50;
static const uint32_t LAUNCH_FOR_MS = 30000, LAUNCH_GAP_MS = 2000, LAUNCH_WITHIN_MS = 120000;
static const float    MOVE_M = 20;                           // while recording, must move this far every...
// ...this many minutes (S.stopMin, default 10, from the app), or the sail is over
static const uint32_t PAD_GPS_NAP_MS = 60000;                // on the pad this long = indoors on the charger: rest until it's lifted
// A dinghy doesn't hold 30 knots (35 mph); a car does. Faster than that for 20 s means the puck is on the road:
// no track is started (one that began with the drive is binned), and the drive doesn't keep the puck awake.
static const float    ROAD_KN = 30;
static const uint32_t ROAD_FOR_MS = 20000;
static const uint32_t ROAD_CLEAR_MS = 5UL * 60 * 1000;       // back to normal after this long without road speed
static const uint32_t ROAD_BIN_MS = 3UL * 60 * 1000;         // a track younger than this when the road speed came is the drive itself
static const uint32_t REST_AFTER_MS = 3UL * 60 * 1000;       // off the pad, not recording, and nothing has tilted or gone anywhere for this long: rest
static const float    REST_TILT_DEG = 3.0f;                  // tilted this far from how it lay = somebody is at the boat: wake up
static const float    REST_BUMP_MS2 = 2.0f;                  // ...or a knock this much off 1 g (a trolley over a kerb)
static const uint32_t REST_FIX_WAIT_MS = 10UL * 60 * 1000;   // no resting before the GPS has had its first fix, or this long to try for one
static const uint32_t FLASH_RESERVE = 96 * 1024;             // stop writing when this little is left
static const int      ORIENT_LEARN_S = 30;                   // still this long = which way up it's mounted is learnt (the first time)
static const int      ORIENT_RELEARN_S = 600;                // ...and this long the other way up before a learnt one is changed (a capsize isn't a new mounting)
static const uint32_t SENSOR_RETRY_MS = 15000;               // a GPS or IMU that didn't answer at start-up is asked again this often
static const uint32_t WDT_S = 30;                            // the loop stuck this long (a hung I2C or GPS call) = restart, rather than sit there draining the battery
static const uint32_t OTA_PROBATION_MS = 120000;             // new firmware must have run this long before going to sleep can confirm it
// points a second while moving (1 while still) is a setting (S.recHz, 1/2/5/10, from the app): 5 is plenty for a dinghy and
// in the compact format about 18 h of sailing fits in 4.5 MB; 10 halves that, 2 doubles it

static const char *TRK_DIR = "/trk";

SFE_UBLOX_GNSS_SERIAL gnss;
Adafruit_BNO08x bno(-1);
Preferences prefs;

bool gpsOk = false, imuOk = false, fsOk = false;
uint32_t gpsBaud = 0;

// ---------- latest readings ----------
struct {
  uint8_t fix = 0, sats = 0;
  int32_t lat = 0, lon = 0;          // degrees * 1e7
  float sogKn = 0, cogDeg = 0, hAccM = 0;
  uint64_t tMs = 0;                  // UTC epoch ms from the GPS, 0 until it has date and time
  uint32_t pvtThisSecond = 0;
  float rateHz = 0;
  bool fresh = false;                // a new fix arrived since last looked
} gps;

struct {
  float upX = 0, upY = 0, upZ = 1;   // world "up" seen from the puck (from the game rotation vector)
  float headingX = NAN;              // compass heading of the puck's X axis (from the rotation vector, needs the magnetometer)
  uint8_t magStatus = 0;             // 0 unreliable .. 3 good
  float heel = 0, pitch = 0;         // boat frame, after mounting + level corrections
  float restUpZ = 0; int restN = 0;  // learning which way up
} imu;

// ---------- settings (kept in NVS) ----------
struct Settings {
  int puck = 1;
  String key = "";                   // issued by the server to the owner's account; "" until the puck has been set up
  float levelUp[3] = {0, 0, 1};      // "up" seen from the puck with the boat sat level (the Level button). Kept in the puck's
                                     // own frame so it stays right whatever the twist is later learnt to be
  float twist = 0;
  bool twistLearned = false, flipHeel = false;
  int orientation = 0;               // 0 unknown, 1 deck (IMU up), 2 under the thwart (IMU down)
  bool orientSet = false;            // the owner said which way up from the app: gravity doesn't overrule that
  bool autoRec = true, autoOff = true;
  int recHz = 5;                     // points a second while the boat is moving: 1, 2, 5 or 10
  int stopMin = 10;                  // minutes without moving 20 m = the sail is over
  int sleepMin = 30;                 // minutes still off the pad = go to sleep (if autoOff)
  bool configured = false;           // someone has set it up from the app
} S;

#include "ble.h"                     // needs S and FW

static const int NVS_SCHEMA = 2;     // bump when the meaning of a stored key changes (2: level kept as a vector, lux/luy/luz, not zh/zp)

// which way up it is mounted; until that's known, whichever way up it is right now
static bool mountedInverted() { return S.orientation == 2 || (S.orientation == 0 && imu.upZ < 0); }
// the bow and starboard directions in the puck's own frame (its X is S.twist degrees clockwise of the bow, seen from above)
static void mountAxes(bool inv, float &bowX, float &bowY, float &stbX, float &stbY) {
  const float t = S.twist * DEG_TO_RAD;
  bowX = cosf(t); bowY = inv ? -sinf(t) : sinf(t);
  stbX = sinf(t); stbY = inv ? cosf(t) : -cosf(t);
}

static void loadSettings() {
  prefs.begin("puck", false);
  // The bench firmware used the same NVS namespace with its own calibration keys (and an older puck firmware
  // kept a few more). The first boot of this firmware clears just those, so a stale zero or flip from the
  // breadboard days can't skew the heel. The key and the puck number are kept.
  if (!prefs.isKey("wbv")) {
    static const char *const old[] = {"zh", "zp", "zr", "flip", "flipp", "twist", "twl", "orient", "swap", "atw"};
    for (const char *k : old) if (prefs.isKey(k)) prefs.remove(k);
    prefs.putInt("wbv", NVS_SCHEMA);
  }
  // the hotspot name and password went with the WiFi (26 Oct); "configured" used to be guessed from the ssid key
  if (!prefs.isKey("cfg") && prefs.isKey("ssid")) prefs.putBool("cfg", true);
  for (const char *k : {"ssid", "pass", "rate"}) if (prefs.isKey(k)) prefs.remove(k);
  S.configured = prefs.getBool("cfg", false);
  S.puck = prefs.getInt("puck", 1);
  S.key = prefs.getString("key", "");
  S.twist = prefs.getFloat("twist", 0);
  S.twistLearned = prefs.getBool("twl", false);
  S.flipHeel = prefs.getBool("flip", false);
  S.orientation = prefs.getInt("orient", 0);
  S.orientSet = prefs.getBool("oset", false);
  S.levelUp[0] = prefs.getFloat("lux", 0); S.levelUp[1] = prefs.getFloat("luy", 0); S.levelUp[2] = prefs.getFloat("luz", 1);
  bool migrated = false;
  if (prefs.getInt("wbv", NVS_SCHEMA) < 2) {
    // Firmware before this kept the level as two boat-frame angles (heel = ±atan2(-upStb, upZ) - zh,
    // pitch = atan2(-upBow, upZ) - zp), which went wrong when the twist was learnt afterwards. Turn them into the
    // "up" they stood for, with the twist and mounting as stored, so a puck that was levelled still reads the same.
    // (zh and zp are left where they are: if this firmware is rolled back, the old one still finds its level.)
    const float zh = constrain(prefs.getFloat("zh", 0), -80.0f, 80.0f) * DEG_TO_RAD * (S.flipHeel ? -1 : 1);
    const float zp = constrain(prefs.getFloat("zp", 0), -80.0f, 80.0f) * DEG_TO_RAD;
    const bool inv = S.orientation == 2;
    float bowX, bowY, stbX, stbY; mountAxes(inv, bowX, bowY, stbX, stbY);
    const float uBow = -tanf(zp), uStb = -tanf(zh);          // per unit of "up" along the mast
    S.levelUp[0] = uBow * bowX + uStb * stbX; S.levelUp[1] = uBow * bowY + uStb * stbY; S.levelUp[2] = inv ? -1 : 1;
    migrated = true;
  }
  const float n = sqrtf(S.levelUp[0] * S.levelUp[0] + S.levelUp[1] * S.levelUp[1] + S.levelUp[2] * S.levelUp[2]);
  if (n > 0.1f && n < 10) for (float &v : S.levelUp) v /= n;
  else { S.levelUp[0] = S.levelUp[1] = 0; S.levelUp[2] = 1; }         // nonsense (or nan) in the store: no level set
  if (migrated) { prefs.putFloat("lux", S.levelUp[0]); prefs.putFloat("luy", S.levelUp[1]); prefs.putFloat("luz", S.levelUp[2]); }
  if (prefs.getInt("wbv", 0) != NVS_SCHEMA) prefs.putInt("wbv", NVS_SCHEMA);     // after the level has been carried over
  S.autoRec = prefs.getBool("arec", true); S.autoOff = prefs.getBool("auto", true);
  S.recHz = prefs.getInt("rhz", 5);
  S.stopMin = prefs.getInt("stopm", 10); S.sleepMin = prefs.getInt("slpm", 30);
}

static void saveSettings() {
  prefs.putInt("puck", S.puck);
  prefs.putString("key", S.key);
  prefs.putFloat("lux", S.levelUp[0]); prefs.putFloat("luy", S.levelUp[1]); prefs.putFloat("luz", S.levelUp[2]);
  prefs.putFloat("twist", S.twist);
  prefs.putBool("twl", S.twistLearned);
  prefs.putBool("flip", S.flipHeel);
  prefs.putInt("orient", S.orientation); prefs.putBool("oset", S.orientSet);
  prefs.putBool("arec", S.autoRec); prefs.putBool("auto", S.autoOff);
  prefs.putInt("rhz", S.recHz);
  prefs.putInt("stopm", S.stopMin); prefs.putInt("slpm", S.sleepMin);
  if (S.configured) prefs.putBool("cfg", true);
}

// ---------- state ----------
bool onPad = false, battFull = false;
float battMv = 0;
uint32_t lastActive = 0;             // last movement, button press or app command: the auto-off clock
bool flashFull = false;
bool transferring = false;           // a track or firmware image is moving over Bluetooth: LED steady
// Resting: left alone (or on the pad), the GPS goes to standby and the IMU drops from sensor fusion to its bare
// accelerometer. BLE stays up, so the app still finds it. Off the pad a tilt or a knock ends it, and the GPS is back
// with a hot start a second or two later; on the pad, being lifted does. Never while a track is being recorded.
bool resting = false, restRefSet = false, gpsEverFixed = false;
float restRef[3] = {0, 0, 1}, quietRef[3] = {0, 0, 1};      // "up" as it lay when it went to rest / when it last moved
uint32_t lastMotion = 0, lastRestSample = 0, lastImuEvent = 0;
// What the battery really does: seconds awake off the pad since it last sat there full. Kept through sleep (not a
// reset or a re-flash), and thrown away by a part-way top-up, so the app can say "22% used in 2 h 10 min".
RTC_DATA_ATTR uint32_t awakeSinceFull = 0;
RTC_DATA_ATTR uint8_t sinceFullKnown = 0;
bool appPendingVerify = false;        // new firmware on probation: see verifyRollbackLater at the top
static void pollButton();
static void busyService();
// the pairing window: an app may give the puck a key without proving it holds one
bool pairing = false; uint32_t pairingSince = 0;
static bool pairingOpen() { return !S.key.length() || (pairing && millis() - pairingSince < PAIR_WINDOW_MS); }
static void openPairing() { pairing = true; pairingSince = millis(); Serial.println("Pairing window open for 10 minutes: an app can set this puck up now."); }
static void closePairing(const char *why) { if (pairing) { pairing = false; Serial.printf("Pairing window closed (%s).\n", why); } }

// the clock: epoch ms = millis() + clockOffset. The GPS sets it; until it has, the phone's time (sent when the app
// connects) will do, so a track started by hand indoors still gets a proper name.
int64_t clockOffset = 0; bool clockSet = false, clockFromGps = false;
static uint64_t nowMs() { return clockSet ? (uint64_t)((int64_t)millis() + clockOffset) : 0; }
static void setClock(uint64_t epochMs, bool fromGps) {
  if (clockFromGps && !fromGps) return;
  clockOffset = (int64_t)epochMs - (int64_t)millis(); clockSet = true; clockFromGps = fromGps;
}

// recording
bool recording = false, recManual = false;
bool onRoad = false; uint32_t fastSince = 0, lastFast = 0;   // see ROAD_KN
File rec; String recName;
uint32_t recStarted = 0, recLines = 0, lastPointMs = 0, lastFlush = 0;
// where the boat was last at rest, to spot it moving off; and where it last was, to spot it stopping
bool haveRest = false; int32_t restLat = 0, restLon = 0; uint32_t stillSince = 0, movingSince = 0;
int32_t moveLat = 0, moveLon = 0; uint32_t lastMoveMs = 0, lastUsableFix = 0;
// no rest point yet since it was switched on (or lifted off the pad): a boat clearly under way may start a track
// without one (LAUNCH_KN). Not after a track has been stopped: that waits for the boat to sit still again.
bool launchOk = true; uint32_t launchSince = 0, launchLastOk = 0; int32_t launchLat = 0, launchLon = 0;
// The minute before the boat moved off: a ring of the latest points, encoded into the file when a track starts
static const int PRE_POINTS = 400;                   // 80 s at 5 Hz (40 s at 10)
TrackPoint *pre = nullptr; int preHead = 0, preLen = 0;
TrackWriter trk;                                     // the open track's encoder

// ---------- small helpers ----------
static int64_t daysFromCivil(int y, unsigned m, unsigned d) {   // Howard Hinnant's algorithm
  y -= m <= 2;
  const int64_t era = (y >= 0 ? y : y - 399) / 400;
  const unsigned yoe = (unsigned)(y - era * 400);
  const unsigned doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
  const unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
  return era * 146097 + (int64_t)doe - 719468;
}
static void civilFromDays(int64_t z, int &y, unsigned &m, unsigned &d) {
  z += 719468;
  const int64_t era = (z >= 0 ? z : z - 146096) / 146097;
  const unsigned doe = (unsigned)(z - era * 146097);
  const unsigned yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
  const int64_t yy = (int64_t)yoe + era * 400;
  const unsigned doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
  const unsigned mp = (5 * doy + 2) / 153;
  d = doy - (153 * mp + 2) / 5 + 1; m = mp < 10 ? mp + 3 : mp - 9; y = (int)(yy + (m <= 2));
}
static float wrap180(float a) { while (a > 180) a -= 360; while (a <= -180) a += 360; return a; }
static float distM(int32_t lat1, int32_t lon1, int32_t lat2, int32_t lon2) {
  const float dlat = (lat2 - lat1) * 1e-7f * 111320.0f;
  const float dlon = (lon2 - lon1) * 1e-7f * 111320.0f * cosf(lat1 * 1e-7f * DEG_TO_RAD);
  return sqrtf(dlat * dlat + dlon * dlon);
}
static float readMilliVolts(int pin) {
  uint32_t sum = 0;
  for (int i = 0; i < 8; i++) sum += analogReadMilliVolts(pin);
  return sum / 8.0f * 2.0f;            // undo the 100k/100k divider
}
static int batteryPct(float mv) {
  static const float V[] = {4200, 4100, 4000, 3900, 3800, 3750, 3700, 3650, 3600, 3500, 3300};
  static const int P[] = {100, 90, 78, 62, 45, 35, 22, 12, 6, 2, 0};
  if (mv >= V[0]) return 100;
  for (int i = 1; i < 11; i++)
    if (mv >= V[i]) return (int)(P[i] + (P[i - 1] - P[i]) * (mv - V[i]) / (V[i - 1] - V[i]));
  return 0;
}
static String jsonStr(const String &s) {     // escape for a JSON string
  String o; o.reserve(s.length() + 4);
  for (char c : s) { if (c == '"' || c == '\\') o += '\\'; if ((uint8_t)c < 32) continue; o += c; }
  return o;
}
// LittleFS has to walk the whole partition to count what's used (slow), so the figure is refreshed every 10 s, not on every ask
static size_t fsFree = 0, fsTotal = 0, fsUnmeasured = 0;   // fsUnmeasured: track bytes written since the last measure
static void measureFs() { if (fsOk) { fsTotal = LittleFS.totalBytes(); fsFree = fsTotal - LittleFS.usedBytes(); fsUnmeasured = 0; } }
static String baseName(File &f) { String n = f.name(); if (n.startsWith("/")) n = n.substring(n.lastIndexOf('/') + 1); return n; }
static String trackPath(const String &name) { return String(TRK_DIR) + "/" + name; }
static bool safeName(const String &n) { return n.length() && n.indexOf('/') < 0 && n.indexOf("..") < 0; }
// every track file in turn (not folders), by bare name and size; the callback mustn't delete while we walk the folder
template <typename F> static void forEachTrack(F fn) {
  File d = LittleFS.open(TRK_DIR);
  if (!d) return;
  for (File f = d.openNextFile(); f; f = d.openNextFile()) if (!f.isDirectory()) fn(baseName(f), (size_t)f.size());
  d.close();
}
static int nTracks = 0;                      // counted once a second and after changes, not every loop
static int countTracks() { int n = 0; forEachTrack([&](const String &, size_t) { n++; }); nTracks = n; return n; }
static int pendingCount() { return nTracks - (recording ? 1 : 0); }
// the names, one per line, so a caller can delete as it goes (deleting while walking the folder isn't safe)
static String trackNames() { String names; forEachTrack([&](const String &n, size_t) { names += n + "\n"; }); return names; }
// at start-up: a track file with no complete point in it (a reset before the first write reached the flash leaves
// one, empty or just the header) is no use, and the app trips over it
static void binEmptyTracks() {
  String names;
  forEachTrack([&](const String &n, size_t size) { if (size < 8 + 25) names += n + "\n"; });
  for (int s = 0; s < (int)names.length();) { const int e = names.indexOf('\n', s); LittleFS.remove(trackPath(names.substring(s, e))); s = e + 1; }
}

// words for the status line and the app, so they can't drift apart
static const char *B(bool b) { return b ? "true" : "false"; }
static const char *orientName() { return S.orientation == 1 ? "deck" : S.orientation == 2 ? "thwart" : "unknown"; }
static const char *chargeName() { return !onPad ? "not" : battFull ? "full" : "charging"; }
// ---------- GPS ----------
// fixes a second: the logging rate while moving, but never below 4 so moving off is still spotted quickly
// (4 for 2 Hz logging, so every other fix is a point: at 5 the points came 0.6 s apart). 10 Hz costs the GPS
// ~10 mA more than 5 and at 5 Hz logging half of it was thrown away.
static int navHz() { return S.recHz >= 5 ? S.recHz : S.recHz == 2 ? 4 : 5; }
// everything the puck asks of the GPS, in one place: at start-up, after a rest, and again if it ever falls silent
static void gpsConfigure() {
  gnss.setUART1Output(COM_TYPE_UBX);
  gnss.setDynamicModel(DYN_MODEL_SEA);
  gnss.setNavigationFrequency(navHz());
  gnss.setAutoPVT(true);
}
static const uint32_t GPS_BAUDS[] = {38400, 115200, 9600, 57600, 230400};
RTC_DATA_ATTR uint32_t gpsBaudKept = 0;        // the speed the GPS last answered at, kept through sleep (gpsBackToSleep)
static bool gpsTry(uint32_t baud, uint16_t waitMs) {      // is the GPS there at this speed?
  Serial1.setRxBufferSize(4096);
  Serial1.begin(baud, SERIAL_8N1, PIN_GPS_RX, PIN_GPS_TX);
  delay(50);
  if (gnss.begin(Serial1, waitMs)) { gpsBaud = gpsBaudKept = baud; return true; }
  Serial1.end();
  return false;
}
static bool startGps() {
  for (uint32_t b : GPS_BAUDS) { esp_task_wdt_reset(); if (gpsTry(b, 1200)) break; }
  if (!gpsBaud) return false;
  gpsConfigure();
  return true;
}
// A wake that turns out to be a knock on the button goes straight back to sleep. But the chip's boot messages come
// out of GPIO43 on every wake, which is the GPS's RX, and any byte there brings the GPS out of standby: it would
// then sit awake, flattening the battery, while the puck sleeps. So say goodnight to it again first.
static void gpsBackToSleep() {
  if (!gpsBaudKept) return;                    // never heard from it: there is nothing to tell
  Serial1.begin(gpsBaudKept, SERIAL_8N1, PIN_GPS_RX, PIN_GPS_TX);
  delay(50);
  gnss.begin(Serial1, 1200);                   // (if it was asleep after all this wakes it; begin waits until it answers)
  gnss.powerOffWithInterrupt(0, VAL_RXM_PMREQ_WAKEUPSOURCE_UARTRX);
  Serial1.flush(); delay(20);                  // the whole message out before the UART stops with the chip
}

// The GPS is the biggest draw after the radio, and pointless while the puck is on a charger indoors or sat on a
// trolley: in standby it keeps what it knows about the sky, and any byte on its UART wakes it for a hot start.
bool gpsNapping = false;
static void gpsNap() {
  if (!gpsOk || gpsNapping) return;
  gnss.powerOffWithInterrupt(0, VAL_RXM_PMREQ_WAKEUPSOURCE_UARTRX);
  gpsNapping = true; gps.fix = 0; gps.sats = 0; gps.sogKn = 0; gps.rateHz = 0;
}
static void gpsWake() {
  if (!gpsOk || !gpsNapping) return;
  Serial1.write(0xFF); delay(100);           // any byte wakes it
  // It should come back as it was (the settings live in its battery-backed memory), but a sail hangs on it:
  // say it all again, after a pause if it wasn't listening yet.
  if (!gnss.setNavigationFrequency(navHz())) delay(400);
  gpsConfigure();
  gpsNapping = false;
}

static void pollGps() {
  if (!gpsOk || gpsNapping || !gnss.getPVT()) return;
  gps.fix = gnss.getFixType();
  gps.sats = gnss.getSIV();
  gps.lat = gnss.getLatitude();
  gps.lon = gnss.getLongitude();
  gps.sogKn = gnss.getGroundSpeed() / 1000.0f * 1.943844f;
  gps.cogDeg = gnss.getHeading() / 1e5f;
  gps.hAccM = gnss.getHorizontalAccEst() / 1000.0f;
  if (gnss.getDateValid() && gnss.getTimeValid()) {
    const int64_t days = daysFromCivil(gnss.getYear(), gnss.getMonth(), gnss.getDay());
    gps.tMs = (uint64_t)((days * 86400 + gnss.getHour() * 3600 + gnss.getMinute() * 60 + gnss.getSecond()) * 1000LL + gnss.getMillisecond());
    setClock(gps.tMs, true);
  }
  if (gps.fix >= 3) gpsEverFixed = true;
  gps.pvtThisSecond++; gps.fresh = true;
  // the auto-off clock is kept going by onFix, once the speed has held: one jittery reading indoors must not keep the puck awake
}

// ---------- IMU ----------
static bool enableImuReports() {
  // resting: the accelerometer alone at 5 Hz says which way is up and feels a knock, for a fraction of the fusion's draw
  if (resting) return bno.enableReport(SH2_ACCELEROMETER, 200000);
  bool ok = bno.enableReport(SH2_GAME_ROTATION_VECTOR, 20000);        // 50 Hz, gyro + accel: heel and pitch
  // with the magnetometer: heading, so the twist can be learnt. 10 Hz while learning, 1 Hz once it's known (~5 mA)
  bno.enableReport(SH2_ROTATION_VECTOR, S.twistLearned ? 1000000 : 100000);
  return ok;
}
static bool imuTry() { return bno.begin_I2C(BNO08x_I2CADDR_DEFAULT, &Wire) && enableImuReports(); }
static bool startImu() {
  Wire.begin(PIN_SDA, PIN_SCL);
  Wire.setClock(100000);
  // the BNO085 is slow to wake after power-up and sometimes misses the first hello: ask a few times
  for (int i = 0; i < 5; i++) {
    if (imuTry()) return true;
    delay(300);
  }
  return false;
}

// Heel and pitch in the boat's frame of an "up" seen in the puck's frame, from the mounting twist and which way up
// it is. "Up" has a part along the bow when the bow is raised, and a part away from starboard when that side is down:
static void anglesOf(const float u[3], float &heel, float &pitch) {
  const bool inv = mountedInverted();
  float bowX, bowY, stbX, stbY; mountAxes(inv, bowX, bowY, stbX, stbY);
  const float upZ = inv ? -u[2] : u[2];
  const float upBow = u[0] * bowX + u[1] * bowY;
  const float upStb = u[0] * stbX + u[1] * stbY;
  heel = atan2f(-upStb, upZ) * RAD_TO_DEG;              // + = heeled to starboard
  pitch = atan2f(upBow, upZ) * RAD_TO_DEG;              // + = bow up (it was the other way round until Dec 2026)
}
// "Up" as it would be seen had the puck been mounted dead level: turned by the smallest rotation that takes the
// levelled "up" (S.levelUp) onto the puck's own Z. Done in the puck's frame, before the twist comes into it, so
// learning the twist later doesn't upset the level.
static void levelled(const float v[3], float out[3]) {
  const float s = S.levelUp[2] < 0 ? -1.0f : 1.0f;                    // Z points down under the thwart
  const float wx = S.levelUp[1] * s, wy = -S.levelUp[0] * s;          // levelUp x (0, 0, s); its Z part is 0
  const float k = 1.0f / (1.0f + S.levelUp[2] * s);                   // 1 / (1 + cos of the angle): never less than 1 underneath
  const float qx = wy * v[2], qy = -wx * v[2], qz = wx * v[1] - wy * v[0];      // w x v
  out[0] = v[0] + qx + k * (wy * qz);                                 // v + w x v + (w x (w x v)) / (1 + cos)
  out[1] = v[1] + qy - k * (wx * qz);
  out[2] = v[2] + qz + k * (wx * qy - wy * qx);
}
static void boatAngles() {
  const float up[3] = {imu.upX, imu.upY, imu.upZ};
  float u[3]; levelled(up, u);
  float heel, pitch; anglesOf(u, heel, pitch);
  imu.heel = S.flipHeel ? -heel : heel;
  imu.pitch = pitch;
}

static float angleFrom(const float ref[3]) {     // degrees between "up" now and a remembered "up"
  const float d = constrain(ref[0] * imu.upX + ref[1] * imu.upY + ref[2] * imu.upZ, -1.0f, 1.0f);
  return acosf(d) * RAD_TO_DEG;
}
static void leaveRest(const char *why);
static void pollImu() {
  if (!imuOk) return;
  if (bno.wasReset()) enableImuReports();
  sh2_SensorValue_t v;
  while (bno.getSensorEvent(&v)) {
    lastImuEvent = millis();
    if (v.sensorId == SH2_GAME_ROTATION_VECTOR) {
      const float w = v.un.gameRotationVector.real, x = v.un.gameRotationVector.i,
                  y = v.un.gameRotationVector.j, z = v.un.gameRotationVector.k;
      imu.upX = 2 * (x * z - w * y);
      imu.upY = 2 * (y * z + w * x);
      imu.upZ = 1 - 2 * (x * x + y * y);
    } else if (v.sensorId == SH2_ROTATION_VECTOR) {
      const float w = v.un.rotationVector.real, x = v.un.rotationVector.i,
                  y = v.un.rotationVector.j, z = v.un.rotationVector.k;
      // the puck's X axis in the world (east, north): first column of the rotation matrix
      const float east = 1 - 2 * (y * y + z * z), north = 2 * (x * y + w * z);
      imu.headingX = fmodf(atan2f(east, north) * RAD_TO_DEG + 360, 360);
      imu.magStatus = v.status & 3;
    } else if (v.sensorId == SH2_ACCELEROMETER) {
      // sat still, what the accelerometer feels is the ground pushing up: the same "up" the fusion gives
      const float ax = v.un.accelerometer.x, ay = v.un.accelerometer.y, az = v.un.accelerometer.z;
      const float g = sqrtf(ax * ax + ay * ay + az * az);
      if (g > 1) {
        imu.upX = ax / g; imu.upY = ay / g; imu.upZ = az / g;
        lastRestSample = millis();
        if (resting && !restRefSet) { restRef[0] = imu.upX; restRef[1] = imu.upY; restRef[2] = imu.upZ; restRefSet = true; }
        // on the pad it's being lifted that counts (everySecond); off it, a tilt or a knock means someone is at the boat
        else if (resting && !onPad && (angleFrom(restRef) > REST_TILT_DEG || fabsf(g - 9.81f) > REST_BUMP_MS2)) leaveRest("it moved");
      }
    }
  }
  boatAngles();
}

static void enterRest(const char *why) {
  if (resting) return;
  resting = true; restRefSet = false; lastRestSample = millis();
  gpsNap();
  if (imuOk) { bno.enableReport(SH2_GAME_ROTATION_VECTOR, 0); bno.enableReport(SH2_ROTATION_VECTOR, 0); enableImuReports(); }
  Serial.printf("Resting (%s): GPS in standby until it %s.\n", why, onPad ? "is lifted off the pad" : "moves");
}

// the app and the serial monitor both calibrate, through these
static void calLevel() {          // "up" as the puck sees it now is what level looks like: heel and pitch read 0 here
  const float n = sqrtf(imu.upX * imu.upX + imu.upY * imu.upY + imu.upZ * imu.upZ);
  if (n > 0.5f) { S.levelUp[0] = imu.upX / n; S.levelUp[1] = imu.upY / n; S.levelUp[2] = imu.upZ / n; }
  saveSettings();
}
static void calFlipHeel() {       // starboard reads as port: flip the sign (level still reads 0)
  S.flipHeel = !S.flipHeel; saveSettings();
}
// A heel flip made while the twist wasn't known was a patch for exactly that (a puck turned stern-first reads port as
// starboard until the twist is learnt). Once the twist is known the sign comes right by itself, so the patch goes.
static void twistNowKnown() { if (!S.twistLearned) { S.twistLearned = true; S.flipHeel = false; } }
static void setTwist(float deg) { S.twist = wrap180(deg); twistNowKnown(); saveSettings(); if (imuOk) enableImuReports(); }
static void calReset() {
  S.levelUp[0] = S.levelUp[1] = 0; S.levelUp[2] = 1; S.twist = 0; S.twistLearned = false; S.flipHeel = false;
  S.orientation = 0; S.orientSet = false; saveSettings(); if (imuOk) enableImuReports();
}

// which way up (at rest) and the mounting twist (while sailing straight): learnt in the background, once a second
static void learnMounting() {
  if (!imuOk) return;
  // Which way up: half a minute still settles it the first time. After that gravity only overrules what was learnt
  // after ten minutes the other way up, never during a track (a capsized boat is not a puck moved to the thwart),
  // never on the pad (it charges whichever way up it's put down), and never if the owner said which from the app.
  const bool still = gps.fix >= 2 ? gps.sogKn < STILL_KN : true;
  const bool mayLearn = still && (!S.orientation || (!S.orientSet && !recording && !onPad));
  if (mayLearn) {
    imu.restUpZ += imu.upZ; imu.restN++;
    if (imu.restN >= (S.orientation ? ORIENT_RELEARN_S : ORIENT_LEARN_S)) {
      const float avg = imu.restUpZ / imu.restN;
      const int o = avg > 0.5f ? 1 : avg < -0.5f ? 2 : 0;
      if (o && o != S.orientation) { S.orientation = o; saveSettings(); }
      imu.restUpZ = 0; imu.restN = 0;
    }
  } else { imu.restUpZ = 0; imu.restN = 0; }

  static float lastCog = 0; static uint32_t lastSave = 0; static int goingFor = 0;
  // only a boat really under way counts: 2 kn or more for 15 s running, with a clean fix (GPS jitter on the bench can spike to 4 kn)
  const bool underWay = gps.fix >= 3 && gps.sogKn > 2.0f && gps.hAccM < 3;
  goingFor = underWay ? goingFor + 1 : 0;
  if (!isnan(imu.headingX) && imu.magStatus >= 2 && goingFor >= 15) {
    const float turn = fabsf(wrap180(gps.cogDeg - lastCog));
    if (turn < 3) {                                           // sailing straight: the puck's X is twist degrees clockwise of the course
      const float err = wrap180((imu.headingX - gps.cogDeg) - S.twist);
      S.twist = wrap180(S.twist + err * (S.twistLearned ? 0.02f : 0.2f));
      static int settled = 0;
      if (fabsf(err) < 5) settled++; else settled = 0;
      if (settled > 60 && !S.twistLearned) { twistNowKnown(); saveSettings(); enableImuReports(); }
      if (millis() - lastSave > 120000) { lastSave = millis(); saveSettings(); }
    }
  }
  lastCog = gps.cogDeg;
}

// ---------- recording ----------
static void preAdd(const TrackPoint &p) {
  if (!pre) return;
  pre[preHead] = p; preHead = (preHead + 1) % PRE_POINTS; if (preLen < PRE_POINTS) preLen++;
}
static size_t preDrain(File &f) {                    // encode the ring into the new file, oldest first
  size_t wrote = 0;
  if (pre) {
    int i = (preHead + PRE_POINTS - preLen) % PRE_POINTS;
    uint8_t b[25];
    for (int k = 0; k < preLen; k++) { const int n = trk.encode(pre[i], b); f.write(b, n); wrote += n; i = (i + 1) % PRE_POINTS; }
  }
  preLen = 0; preHead = 0;
  return wrote;
}

static void leaveRest(const char *why) {
  if (!resting) return;
  resting = false;
  if (imuOk) { bno.enableReport(SH2_ACCELEROMETER, 0); enableImuReports(); }
  gpsWake();
  // start afresh: nothing from before the rest belongs in the next track, and the boat hasn't been "still" yet.
  // Where it was last at rest (haveRest) is kept, so moving off from here still starts a track.
  preLen = 0; preHead = 0; stillSince = 0; movingSince = 0;
  lastMotion = millis(); quietRef[0] = imu.upX; quietRef[1] = imu.upY; quietRef[2] = imu.upZ;
  Serial.printf("Awake again (%s).\n", why);
}

static void startRecording(bool manual) {
  if (!fsOk || recording) return;
  if (fsFree < FLASH_RESERVE) { flashFull = true; return; }
  leaveRest("recording");
  uint64_t t = nowMs() ? nowMs() : gps.tMs;
  uint32_t up = millis() / 1000;
  char name[48];
  // A track already on the puck is never written over: "notime" names count from when the puck woke, so two
  // sessions can land on the same one. Step the name on (a second, or one) until it's free.
  for (int tries = 0;; tries++) {
    if (t) {
      int y; unsigned mo, d; civilFromDays((int64_t)(t / 1000 / 86400), y, mo, d);
      const uint32_t s = (uint32_t)((t / 1000) % 86400);
      snprintf(name, sizeof name, "%s/puck%d_%04d%02u%02u_%02lu%02lu%02lu.wbt", TRK_DIR, S.puck, y, mo, d,
               (unsigned long)(s / 3600), (unsigned long)(s / 60 % 60), (unsigned long)(s % 60));
    } else snprintf(name, sizeof name, "%s/puck%d_notime_%lu.wbt", TRK_DIR, S.puck, (unsigned long)up);
    if (!LittleFS.exists(name)) break;
    if (tries >= 500) { Serial.println("Couldn't find a free name for the track."); return; }
    if (t) t += 1000; else up++;
  }
  rec = LittleFS.open(name, FILE_WRITE);
  if (!rec) { Serial.println("Couldn't create the track file."); return; }
  uint8_t h[8]; wbtHeader(h, S.puck); rec.write(h, 8);
  trk.reset();
  size_t preBytes = 0;
  if (!manual) preBytes = preDrain(rec); else { preLen = 0; preHead = 0; }
  fsUnmeasured += 8 + preBytes;
  recName = String(name).substring(strlen(TRK_DIR) + 1);
  recording = true; recManual = manual; recStarted = millis(); recLines = 0; lastFlush = millis();
  countTracks();
  moveLat = gps.lat; moveLon = gps.lon; lastMoveMs = millis(); launchSince = 0;
  Serial.printf("Recording %s (%s).\n", recName.c_str(), manual ? "button" : "the boat moved off");
}

static void stopRecording(const char *why) {
  if (!recording) return;
  rec.close(); recording = false;
  Serial.printf("Stopped (%s): %lu points in %s.\n", why, (unsigned long)recLines, recName.c_str());
  // a track with nothing in it is no use to anyone
  if (recLines < 10) { LittleFS.remove(trackPath(recName)); Serial.println("Too short, binned."); }
  countTracks();
  haveRest = false; stillSince = 0; launchOk = false; launchSince = 0;
}

// one GPS fix: log it (at the full rate while moving, once a second while still), and watch for moving off / stopping
static void onFix() {
  const uint32_t m = millis();
  const uint64_t t = clockSet ? nowMs() : gps.tMs;
  const bool moving = gps.sogKn > STILL_KN;
  const uint32_t gap = moving ? 1000 / S.recHz : 1000;
  // fixes come every 1000 / navHz ms, give or take how busy the loop was: one that's up to half a fix early is on time
  if (gps.fix >= 2 && t && (m - lastPointMs + 500 / navHz() >= gap)) {
    lastPointMs = m;
    const TrackPoint pt = {t, gps.lat, gps.lon, gps.sogKn, gps.cogDeg, imu.heel, imu.pitch};
    if (recording) {
      uint8_t b[25]; const int n = trk.encode(pt, b);
      if (rec.write(b, n) != (size_t)n) { Serial.println("!! Flash full, recording stopped."); flashFull = true; stopRecording("flash full"); }
      else {
        recLines++; fsUnmeasured += n;
        // the free-space figure is measured every 10 s by everySecond (walking the flash is slow); between times, estimate from what's been written
        if (m - lastFlush > 5000) { rec.flush(); lastFlush = m; if (fsFree < fsUnmeasured + FLASH_RESERVE) { flashFull = true; stopRecording("flash full"); } }
      }
    } else preAdd(pt);
  }

  // movement from rest. Without a usable fix nothing here runs: the boat counts as not having moved, and the
  // "sail over" clock in everySecond keeps running
  if (gps.fix < 3 || gps.hAccM > 15) return;
  lastUsableFix = m;

  // on the road? (a track started by hand is left alone: whoever pressed the button meant it)
  if (gps.sogKn > ROAD_KN) { lastFast = m; if (!fastSince) fastSince = m; } else fastSince = 0;
  if (!onRoad && fastSince && m - fastSince > ROAD_FOR_MS) {
    onRoad = true;
    Serial.println("Faster than any dinghy for 20 s: on the road. No recording until it's been off the road for 5 minutes.");
    if (recording && !recManual) {
      // a track that began with the drive is binned; a sail that was still open when the car pulled away is kept
      const bool theDrive = m - recStarted < ROAD_BIN_MS;
      const String name = recName;
      stopRecording("on the road");
      if (theDrive && LittleFS.exists(trackPath(name))) { LittleFS.remove(trackPath(name)); countTracks(); Serial.println("That track was the drive: binned."); }
    }
  }
  if (onRoad && m - lastFast > ROAD_CLEAR_MS) { onRoad = false; Serial.println("Off the road."); }
  if (onRoad && !recording) { haveRest = false; stillSince = 0; movingSince = 0; launchOk = false; launchSince = 0; return; }   // nor does the drive count as activity: the puck may sleep

  if (!moving) { if (!stillSince) stillSince = m; movingSince = 0; }
  else { stillSince = 0; if (!movingSince) movingSince = m; }
  // a speed that's held, not one jittery reading (on the bench 25 Oct it started recording on 0.5-2 kn of indoor
  // GPS noise). The same rule keeps the auto-off clock honest.
  const bool underWay = movingSince && m - movingSince > START_MOVING_MS;
  if (underWay) lastActive = lastMotion = m;
  if (!recording) {
    if (stillSince && m - stillSince > STILL_FOR_MS) { haveRest = true; launchOk = false; restLat = gps.lat; restLon = gps.lon; }
    // start: far enough from rest to beat the fix accuracy, and under way
    const bool farEnough = distM(restLat, restLon, gps.lat, gps.lon) > fmaxf(START_M, 4 * gps.hAccM);
    bool go = haveRest && farEnough && underWay;
    // ...or, with no rest point yet (switched on while launching), clearly under way: see LAUNCH_KN
    if (launchSince && (m - launchLastOk > LAUNCH_GAP_MS || m - launchSince > LAUNCH_WITHIN_MS)) launchSince = 0;
    if (!launchOk || haveRest) launchSince = 0;
    else if (gps.hAccM <= LAUNCH_HACC_M && gps.sogKn > LAUNCH_KN) {
      if (!launchSince) { launchSince = m; launchLat = gps.lat; launchLon = gps.lon; }
      launchLastOk = m;
      if (m - launchSince >= LAUNCH_FOR_MS && distM(launchLat, launchLon, gps.lat, gps.lon) > LAUNCH_M) go = true;
    }
    if (S.autoRec && !onPad && !flashFull && go) startRecording(false);
  } else if (distM(moveLat, moveLon, gps.lat, gps.lon) > MOVE_M) { moveLat = gps.lat; moveLon = gps.lon; lastMoveMs = m; }
  // (the track ends in everySecond, when it hasn't moved on for stopMin minutes)
}

// ---------- LEDs ----------
static void leds(bool on) { digitalWrite(PIN_LED, on); analogWrite(PIN_RING, on ? 255 : 0); }
static void blinkN(int n, uint32_t ms = 80) { for (int i = 0; i < n; i++) { leds(true); delay(ms); leds(false); delay(ms); } }

// a few quick blinks as feedback for a button hold, without stopping the loop (the GPS keeps being read)
static uint32_t burstAt = 0, burstMs = 80; static int burstN = 0;
static void burst(int n, uint32_t ms = 80) { burstN = n; burstMs = ms; burstAt = millis(); }

static void led() {
  const uint32_t m = millis();
  if (burstN) {
    const uint32_t e = m - burstAt;
    if (e < (uint32_t)burstN * 2 * burstMs) { leds((e / burstMs) % 2 == 0); return; }
    burstN = 0;
  }
  bool on;
  if (transferring) on = true;
  else if (flashFull) { const uint32_t p = m % 2000; on = p < 1000 && (p % 200) < 80; }
  else if (pairingOpen()) on = m % 500 < 120;
  else if (recording) { const uint32_t p = m % 1000; on = p < 80 || (p > 200 && p < 280); }
  else if (resting) on = m % 4000 < 40;
  else if (gps.fix >= 3) on = m % 1000 < 100;
  else on = m % 2000 < 60;
  digitalWrite(PIN_LED, on);
  if (!onPad) analogWrite(PIN_RING, on ? 64 : 0);   // a quarter: enough to see, ~2 mA saved
  else if (battFull) analogWrite(PIN_RING, 255);
  else { const float ph = (m % 3000) / 3000.0f * 6.2832f; analogWrite(PIN_RING, (int)(8 + 120 * (1 - cosf(ph)))); }
}

// ---------- sleep ----------
static void armWakeAndSleep() {
  rtc_gpio_pullup_en((gpio_num_t)PIN_BTN);
  rtc_gpio_pulldown_dis((gpio_num_t)PIN_BTN);
  esp_sleep_pd_config(ESP_PD_DOMAIN_RTC_PERIPH, ESP_PD_OPTION_ON);
  esp_sleep_enable_ext0_wakeup((gpio_num_t)PIN_BTN, 0);                        // the button
  // ...or being put on the pad. Not armed while the pad's 5 V is already there: "any high" would wake it at
  // once, so a puck sent to sleep on the pad stays asleep until the button is pressed.
  rtc_gpio_pulldown_en((gpio_num_t)PIN_PAD);
  if (readMilliVolts(PIN_PAD) < 4000) esp_sleep_enable_ext1_wakeup(1ULL << PIN_PAD, ESP_EXT1_WAKEUP_ANY_HIGH);
  esp_deep_sleep_start();
}

// New firmware that no phone has got through to yet, and the puck is off to sleep: settle it now (the rule is at the
// top, by verifyRollbackLater). Not confirmed here = the old firmware is back on the next wake.
static void otaProbationAtSleep() {
  if (!appPendingVerify) return;
  if (!bleEverConnected && bleAdvOk && millis() > OTA_PROBATION_MS && (gpsOk || imuOk)) {
    esp_ota_mark_app_valid_cancel_rollback(); appPendingVerify = false;
    Serial.println("New firmware confirmed (it ran cleanly, and no phone tried to connect).");
  } else Serial.println("New firmware NOT confirmed: the old one comes back on the next wake.");
}

static void goToSleep(const char *why) {
  esp_task_wdt_reset();
  if (recording) stopRecording("sleeping");
  saveSettings();
  otaProbationAtSleep();
  Serial.printf("Sleeping (%s). Press the button or put it on the pad to wake it.\n", why);
  Serial.flush();
  bleStop();
  blinkN(3);
  // already in standby (resting)? Then say nothing: any byte on its UART would wake it, and it would sit awake
  // while the puck sleeps
  if (gpsOk && !gpsNapping) gnss.powerOffWithInterrupt(0, VAL_RXM_PMREQ_WAKEUPSOURCE_UARTRX);
  if (imuOk) { bno.enableReport(SH2_GAME_ROTATION_VECTOR, 0); bno.enableReport(SH2_ROTATION_VECTOR, 0); bno.enableReport(SH2_ACCELEROMETER, 0); }
  delay(50);
  analogWrite(PIN_RING, 0); pinMode(PIN_RING, INPUT);
  armWakeAndSleep();
}

// ---------- what the app sees ----------
static String statusJson() {
  String j; j.reserve(1400);
  char b[600];
  snprintf(b, sizeof b, "{\"ok\":true,\"fw\":\"%s\",\"puck\":%d,\"uptime_s\":%lu,\"time_ms\":%llu,\"autorec\":%s,\"autooff\":%s,\"rec_hz\":%d,\"stop_min\":%d,\"sleep_min\":%d,\"locked\":%s,\"pairing\":%s,\"resting\":%s,\"on_road\":%s,",
           FW, S.puck, (unsigned long)(millis() / 1000), (unsigned long long)nowMs(), B(S.autoRec), B(S.autoOff), S.recHz, S.stopMin, S.sleepMin, B(S.key.length() > 0), B(pairingOpen()), B(resting), B(onRoad));
  j += b;
  snprintf(b, sizeof b, "\"gps\":{\"ok\":%s,\"fix\":%d,\"sats\":%d,\"lat\":%.7f,\"lon\":%.7f,\"sog\":%.2f,\"cog\":%.1f,\"hacc\":%.1f,\"hz\":%.0f},",
           B(gpsOk), gps.fix, gps.sats, gps.lat / 1e7, gps.lon / 1e7, gps.sogKn, gps.cogDeg, gps.hAccM, gps.rateHz);
  j += b;
  // the level as the app has always been told it: what heel and pitch would read, with the boat level, had it not been set
  float zeroHeel, zeroPitch; anglesOf(S.levelUp, zeroHeel, zeroPitch);
  if (S.flipHeel) zeroHeel = -zeroHeel;
  snprintf(b, sizeof b, "\"imu\":{\"ok\":%s,\"heel\":%.1f,\"pitch\":%.1f,\"heading\":%.0f,\"twist\":%.1f,\"twist_learned\":%s,\"orientation\":\"%s\",\"mag\":%d,\"zero_heel\":%.1f,\"zero_pitch\":%.1f,\"flip\":%s},",
           B(imuOk), imu.heel, imu.pitch, isnan(imu.headingX) ? -1.0f : fmodf(imu.headingX - S.twist + 720, 360), S.twist, B(S.twistLearned),
           orientName(), imu.magStatus, zeroHeel, zeroPitch, B(S.flipHeel));
  j += b;
  snprintf(b, sizeof b, "\"batt\":{\"mv\":%d,\"pct\":%d,\"on_pad\":%s,\"charging\":\"%s\",\"since_full_s\":%ld},\"rec\":{\"on\":%s,\"secs\":%lu,\"lines\":%lu,\"file\":\"%s\"},",
           (int)battMv, batteryPct(battMv), B(onPad), chargeName(), sinceFullKnown ? (long)awakeSinceFull : -1L,
           B(recording), (unsigned long)(recording ? (millis() - recStarted) / 1000 : 0), (unsigned long)recLines, recording ? recName.c_str() : "");
  j += b;
  snprintf(b, sizeof b, "\"store\":{\"free_kb\":%u,\"total_kb\":%u,\"files\":%d,\"pending\":%d,\"full\":%s}}",
           (unsigned)(fsFree / 1024), (unsigned)(fsTotal / 1024), nTracks, pendingCount(), B(flashFull));
  j += b;
  return j;
}
// the tracks on the puck, raw .wbt names and sizes (the app decodes them); the one being recorded is marked open
static String tracksJson() {
  String j; j.reserve(80 + nTracks * 100);
  j += "{\"ok\":true,\"tracks\":[";
  bool first = true;
  forEachTrack([&](const String &name, size_t size) {
    if (!first) j += ','; first = false;
    j += "{\"name\":\"" + jsonStr(name) + "\",\"bytes\":" + String((unsigned)size) + ",\"open\":" + B(recording && name == recName) + "}";
  });
  j += "],\"free_kb\":" + String((unsigned)(fsFree / 1024)) + "}";
  return j;
}

static String urlDecode(const String &v) {
  String out; out.reserve(v.length());
  for (size_t i = 0; i < v.length(); i++) {
    const char c = v[i];
    if (c == '+') out += ' ';
    else if (c == '%' && i + 2 < v.length()) { out += (char)strtol(v.substring(i + 1, i + 3).c_str(), nullptr, 16); i += 2; }
    else out += c;
  }
  return out;
}
static void eraseTracks(const char *why) {
  if (recording) stopRecording(why);
  const String names = trackNames();
  for (int s = 0; s < (int)names.length();) { const int e = names.indexOf('\n', s); LittleFS.remove(trackPath(names.substring(s, e))); s = e + 1; esp_task_wdt_reset(); }
  countTracks(); measureFs(); flashFull = false;
  Serial.printf("All tracks erased (%s).\n", why);
}
// "puck=3&key=…&autorec=1": the settings the app sends. A different key to the one it had = a new owner: the old
// owner's tracks go with the old key.
static String applySettings(const String &form, bool &keyChanged) {
  int start = 0; const int oldPuck = S.puck; const String oldKey = S.key;
  keyChanged = false;
  while (start <= (int)form.length()) {
    int amp = form.indexOf('&', start); if (amp < 0) amp = form.length();
    const String kv = form.substring(start, amp); start = amp + 1;
    const int eq = kv.indexOf('='); if (eq < 0) continue;
    const String k = kv.substring(0, eq), v = urlDecode(kv.substring(eq + 1));
    if (k == "puck") { const int n = v.toInt(); if (n >= 1 && n <= 99) S.puck = n; }
    else if (k == "key") { if (v.length()) S.key = v.substring(0, 64); }
    else if (k == "autorec") S.autoRec = v == "1";
    else if (k == "autooff") S.autoOff = v == "1";
    else if (k == "rate") { const int hz = v.toInt(); if (hz == 1 || hz == 2 || hz == 5 || hz == 10) { S.recHz = hz; if (gpsOk && !gpsNapping) gnss.setNavigationFrequency(navHz()); } }
    else if (k == "stopmin") { const int m = v.toInt(); if (m >= 2 && m <= 60) S.stopMin = m; }
    else if (k == "sleepmin") { const int m = v.toInt(); if (m >= 5 && m <= 240) S.sleepMin = m; }
  }
  keyChanged = S.key != oldKey;
  if (keyChanged && oldKey.length()) eraseTracks("new owner");
  if (S.key.length()) closePairing("set up");
  S.configured = true;
  saveSettings();
  if (S.puck != oldPuck || keyChanged) bleAdvRefresh(S.puck, S.key, pendingCount());
  return "Saved.";
}
// told which way up it is: that stands (the learner leaves it alone) until the calibration is cleared
static bool setOrientation(int o) {
  if (o != 1 && o != 2) return false;
  S.orientation = o; S.orientSet = true; saveSettings(); return true;
}
static bool deleteTrack(const String &name) {
  if (!safeName(name) || !LittleFS.exists(trackPath(name))) return false;
  if (recording && name == recName) stopRecording("deleted from the app");
  LittleFS.remove(trackPath(name)); countTracks(); measureFs(); flashFull = fsFree < FLASH_RESERVE;
  return true;
}
// a track's raw bytes from offset to the end, over the data characteristic; the caller reports total and CRC-32
// (of the bytes sent). A big track takes a minute or more: the GPS, a track being recorded meanwhile, the IMU, the
// button and the LED are all kept going from inside the loops here (busyService), so pulling yesterday's sail
// doesn't leave a hole in today's.
static bool streamTrack(const String &name, size_t offset, size_t &total, uint32_t &crc, uint32_t &crcFile) {
  if (!safeName(name) || (recording && name == recName)) return false;
  File f = LittleFS.open(trackPath(name), FILE_READ);
  if (!f) return false;
  total = f.size(); crc = 0; crcFile = 0;
  if (offset > total) { f.close(); return false; }
  transferring = true; led();
  uint8_t buf[244]; size_t n;
  while ((n = f.read(buf, sizeof buf)) > 0) { crcFile = esp_rom_crc32_le(crcFile, buf, n); busyService(); }   // the whole file, so the app can check what it has assembled
  bool ok = f.seek(offset);
  const size_t chunk = bleChunk();
  while (ok && (n = f.read(buf, min(chunk, sizeof buf))) > 0) {
    if (!bleData(buf, n)) { ok = false; break; }
    crc = esp_rom_crc32_le(crc, buf, n);
    busyService();
  }
  f.close();
  transferring = false;
  lastActive = millis();
  Serial.printf("Sent %s from %u: %s\n", name.c_str(), (unsigned)offset, ok ? "ok" : "not finished (link dropped?)");
  return ok;
}
// CRC-32 of a track's first len bytes: the app asks before it carries on with a pull that was cut off, to be sure
// what it already holds is what's on the puck
static bool trackCrc(const String &name, size_t len, uint32_t &crc) {
  if (!safeName(name)) return false;
  File f = LittleFS.open(trackPath(name), FILE_READ);
  if (!f) return false;
  if (len > f.size()) { f.close(); return false; }
  crc = 0;
  uint8_t buf[256]; size_t left = len;
  while (left) {
    const size_t n = f.read(buf, min(left, sizeof buf));
    if (!n) break;
    crc = esp_rom_crc32_le(crc, buf, n); left -= n;
    busyService();
  }
  f.close();
  return left == 0;
}
// firmware over Bluetooth, in pieces
static void otaAbort() { if (Update.isRunning()) Update.abort(); transferring = false; }      // drop a half-sent image, LED back to normal
static bool otaBegin(size_t bytes) {
  otaAbort();                                   // one that was cut off part-way must not stop this one starting
  if (recording) stopRecording("firmware update");
  if (!Update.begin(bytes)) return false;
  transferring = true; led();
  return true;
}
static bool otaWrite(const uint8_t *data, size_t len) { return Update.write((uint8_t *)data, len) == len; }
static bool otaEnd() {
  esp_task_wdt_reset();                         // checking the whole image takes a moment
  const bool ok = Update.end(true);
  otaAbort();
  return ok;
}
// a restart that was asked for: the track is closed and the settings saved first
static void restartPuck(const char *why) {
  if (recording) stopRecording(why);
  saveSettings();
  Serial.printf("Restarting (%s).\n", why); Serial.flush();
  ESP.restart();
}
static void bleNote(const char *what) { Serial.printf("BLE: %s\n", what); lastActive = millis(); }
static void bleAuthed() {
  if (appPendingVerify) { esp_ota_mark_app_valid_cancel_rollback(); appPendingVerify = false; Serial.println("New firmware confirmed."); }
}

// ---------- button ----------
static void pollButton() {
  static bool down = false, seenUp = false; static int holdStage = 0;
  static uint32_t tDown = 0, tChange = 0;
  const bool pressed = digitalRead(PIN_BTN) == LOW;
  const uint32_t m = millis();
  // the press that woke the puck is still going when this first runs: it mustn't count as a tap (or a 2 s hold!)
  if (!seenUp) { if (pressed) return; seenUp = true; }
  if (pressed != down && m - tChange > 30) {
    down = pressed; tChange = m; lastActive = m;
    if (down) { tDown = m; holdStage = 0; }
    else {
      if (holdStage == 0) { if (recording) stopRecording("button"); else startRecording(true); }   // a tap
      else if (holdStage == 1) goToSleep("button held");                                           // let go after the 2 s blinks
      // holdStage 2: the pairing window opened while held
    }
  }
  if (down && holdStage == 0 && m - tDown >= HOLD_SLEEP_MS) { holdStage = 1; burst(3); }
  if (down && holdStage == 1 && m - tDown >= HOLD_PAIR_MS) { holdStage = 2; burst(5, 50); if (pairing) closePairing("button"); else openPairing(); }
}

// ---------- once a second ----------
static void everySecond() {
  gps.rateHz = gps.pvtThisSecond; gps.pvtThisSecond = 0;
  // An awake GPS reports several times a second, fix or no fix. Ten seconds of nothing means it has lost what it
  // was told (or never heard it after a rest): tell it again, and once a minute after that until it answers.
  static int gpsSilent = 0;
  if (gpsOk && !gpsNapping && gps.rateHz == 0) {
    if (++gpsSilent == 10 || (gpsSilent > 10 && gpsSilent % 60 == 0)) {
      Serial.println("GPS has gone quiet: setting it up again.");
      Serial1.write(0xFF); delay(100);
      gpsConfigure();
    }
  } else gpsSilent = 0;
  battMv = readMilliVolts(PIN_BATT);
  // On the pad = 5 V from the Qi receiver. But once the battery is full the charger stops drawing and most Qi
  // pads drop into standby (LED blinking), so the 5 V goes away while the puck is still sitting there. Keep
  // "on the pad" until it's actually picked up: a tilt from how it lay when the 5 V was last seen, GPS
  // movement, or two hours (ten minutes with no IMU), whichever comes first.
  const bool padMv = readMilliVolts(PIN_PAD) > 4000;
  static uint32_t padLastMv = 0; static float padHeel = 0, padPitch = 0;
  bool padNow = padMv;
  if (padMv) { padLastMv = millis(); padHeel = imu.heel; padPitch = imu.pitch; }
  else if (padLastMv && millis() - padLastMv < (imuOk ? PAD_HOLD_MS : PAD_HOLD_NO_IMU_MS)) {
    const bool tilted = imuOk && (fabsf(imu.heel - padHeel) > PAD_TILT_DEG || fabsf(imu.pitch - padPitch) > PAD_TILT_DEG);
    const bool moving = gps.fix >= 2 && gps.sogKn > STILL_KN;
    if (tilted || moving) padLastMv = 0; else padNow = true;
  } else padLastMv = 0;
  static uint32_t padSince = 0;
  if (padNow != onPad) {
    onPad = padNow; lastActive = millis(); padSince = millis();
    if (onPad) { if (recording) stopRecording("on the pad"); }
    else { leaveRest("lifted off the pad"); lastMotion = millis(); haveRest = false; stillSince = 0; launchOk = true; launchSince = 0; }
  }
  battFull = onPad && battMv >= 4150;
  // "full" is remembered for the whole visit to the pad: once the charger stops, the cell settles back under 4.15 V
  static bool fullThisVisit = false;
  if (!onPad) { fullThisVisit = false; if (sinceFullKnown) awakeSinceFull++; }
  else {
    if (battFull) fullThisVisit = true;
    if (fullThisVisit) { awakeSinceFull = 0; sinceFullKnown = 1; }
    else sinceFullKnown = 0;                    // topped up part-way (so far): the count no longer means anything
  }
  // awake and not resting, the IMU reports 50 times a second: five seconds of nothing and it's asked again
  if (imuOk && !resting && millis() - lastImuEvent > 5000) { enableImuReports(); lastImuEvent = millis(); }
  // A GPS or IMU that didn't answer at start-up (a GPS slow out of standby, the BNO085 missing its hello) would
  // otherwise mean nothing recorded until the next wake: ask again every so often, one quick try at a time. The GPS
  // at the speed it last used and at the others turn about.
  static uint32_t lastProbe = 0; static unsigned probes = 0;
  if ((!gpsOk || !imuOk) && !transferring && millis() - lastProbe > SENSOR_RETRY_MS) {
    if (!gpsOk) {
      const uint32_t baud = gpsBaudKept && probes % 2 == 0 ? gpsBaudKept : GPS_BAUDS[(probes / 2) % 5];
      if (gpsTry(baud, 400)) { gpsConfigure(); gpsOk = true; Serial.printf("GPS found at %lu baud.\n", (unsigned long)baud); }
    }
    if (!imuOk && imuTry()) { imuOk = true; lastImuEvent = lastRestSample = lastMotion = millis(); Serial.println("IMU found."); }
    probes++; lastProbe = millis();
  }

  // The sail is over when the boat hasn't gone 20 m in stopMin minutes; a track started by the button ends the same
  // way. Checked here, not on each fix: time without a usable fix counts as not moving too, so a tap of the button
  // in the kit bag doesn't record until the battery is flat. A dropout shorter than stopMin costs nothing.
  if (recording && millis() - lastMoveMs > (uint32_t)S.stopMin * 60000UL) {
    const bool blind = millis() - lastUsableFix > 60000;
    stopRecording(blind ? "no usable GPS fix for too long" : "still too long");
    if (blind) launchOk = true;                 // if it was a sail after all, it's picked up again when the fix comes back
  }

  // Has the puck been left alone? A tilt, a held speed (onFix), a track being recorded or the app on the line all say no.
  if (!resting) {
    if (imuOk && angleFrom(quietRef) > REST_TILT_DEG) { quietRef[0] = imu.upX; quietRef[1] = imu.upY; quietRef[2] = imu.upZ; lastMotion = millis(); }
    if (recording || bleConnected) lastMotion = millis();
    if (onPad) { if (!recording && millis() - padSince > PAD_GPS_NAP_MS) enterRest("on the pad"); }
    // off the pad it needs the IMU to wake it again, and the GPS must have had its chance at a first fix
    else if (imuOk && gpsOk && !recording && (gpsEverFixed || millis() > REST_FIX_WAIT_MS) && millis() - lastMotion > REST_AFTER_MS) enterRest("left alone");
  } else if (!onPad && imuOk && millis() - lastRestSample > 5000) leaveRest("the IMU went quiet");   // can't feel a tilt: don't trust the rest

  // battery nearly flat: close the track properly and sleep before the protection board cuts the power mid-write
  static int lowFor = 0;
  lowFor = (!onPad && battMv > 2500 && battMv < 3400) ? lowFor + 1 : 0;
  if (lowFor >= 10) goToSleep("battery flat");

  if (pairing && millis() - pairingSince >= PAIR_WINDOW_MS) closePairing("ten minutes");
  learnMounting();
  static int tick = 0; if (++tick % 10 == 0) { measureFs(); countTracks(); }
  if (flashFull && fsFree > FLASH_RESERVE * 2) flashFull = false;
  if (bleConnected) lastActive = millis();      // the app is talking to us: not idle (a tilt alone doesn't count: a boat rocking on its trailer must still let the puck sleep)
  if (pendingCount() != blePendingAdvertised) bleAdvRefresh(S.puck, S.key, pendingCount());   // the advert says how many tracks are waiting
  // (the pairing window the button opened keeps it awake, not the mere lack of a key: an unpaired puck sleeps like any other)
  if (S.autoOff && !onPad && !recording && !pairing && millis() - lastActive > (uint32_t)S.sleepMin * 60000UL) goToSleep("still too long");
}

// Everything that must never wait long: the GPS and the track, the IMU, the button, the LED, the once-a-second jobs.
static void service() {
  static uint32_t lastSec = 0;
  esp_task_wdt_reset();
  pollGps();
  if (gps.fresh) { gps.fresh = false; onFix(); }
  pollImu();
  pollButton();
  led();
  const uint32_t m = millis();
  if (m - lastSec >= 1000) { lastSec = m; everySecond(); }
}
// ...and the same from inside a long job (a track going out, a CRC over a big file), every 40 ms: often enough for
// 10 Hz of GPS, seldom enough not to slow the transfer
static void busyService() {
  static uint32_t last = 0;
  if (millis() - last < 40) return;
  service();
  last = millis();
}

// ---------- serial ----------
static void printStatus() {
  const char *fixTxt[] = {"no fix", "DR", "2D", "3D", "3D+DR", "time"};
  Serial.printf("GPS %s", !gpsOk ? "NONE" : gpsNapping ? "resting" : gps.fix < 6 ? fixTxt[gps.fix] : "?");
  if (gpsOk && !gpsNapping) Serial.printf(" %u sats %.0f Hz +/-%.1f m | %.2f kn %03.0f", gps.sats, gps.rateHz, gps.hAccM, gps.sogKn, gps.cogDeg);
  if (imuOk) Serial.printf(" | heel %+5.1f pitch %+5.1f twist %.0f %s mag %d", imu.heel, imu.pitch, S.twist, orientName(), imu.magStatus);
  Serial.printf(" | batt %.2f V %d%% %s", battMv / 1000, batteryPct(battMv), !onPad ? "off pad" : chargeName());
  Serial.printf(" | ble %s%s", bleConnected ? (bleIsAuthed ? "app" : "connected") : "advertising", pairingOpen() ? " pairing" : "");
  if (recording) Serial.printf(" | REC %lus %lu pts", (unsigned long)((millis() - recStarted) / 1000), (unsigned long)recLines);
  Serial.printf(" | %d track(s), %.1f MB free\n", nTracks, fsFree / 1048576.0);
}
static bool statusPaused = false;     // 'q' stops the 5 s status line so other output can be read
static void help() {
  Serial.printf("\nWakeBack puck %d, firmware %s\n  h help  s status  q pause/resume the status line  i start-up report  r start/stop recording\n"
                "  l list tracks  erase (the whole word) erase all tracks  p pairing window on/off  forget (the whole word) drop the key  x sleep\n"
                "  Puck number, level, heel sign and the rest are set from the app over Bluetooth.\n\n", S.puck, FW);
}
static void report() {
  // what to check when a part is missing: the same hints the old bench sketch gave
  Serial.printf("GPS: %s", gpsOk ? "found" : "NOT FOUND. Check VCC/GND, and that GPS TX goes to D7 and GPS RX to D6.\n");
  if (gpsOk) Serial.printf(" at %lu baud, %d Hz, sea mode\n", (unsigned long)gpsBaud, navHz());
  Serial.printf("IMU: %s\n", imuOk ? "found (BNO085)" : "NOT FOUND. Check VIN/GND, SDA to D4, SCL to D5.");
  Serial.printf("Storage: %s %.1f MB free, %d track(s)\n", fsOk ? "ok," : "NOT WORKING", fsFree / 1048576.0, nTracks);
  Serial.printf("Key: %s. Auto-record %s, %d Hz moving. Twist %.0f%s, mounted %s.\n", S.key.length() ? "set (locked to its owner)" : "NONE (anyone can set it up)",
                S.autoRec ? "on" : "off", S.recHz, S.twist, S.twistLearned ? "" : " (not learnt yet)", S.orientation == 2 ? "under the thwart" : S.orientation == 1 ? "on deck" : "not known yet");
}
static void command(String c) {
  c.trim(); if (!c.length()) return;
  lastActive = millis();
  if (c.equalsIgnoreCase("erase")) { eraseTracks("serial"); return; }
  if (c.equalsIgnoreCase("forget")) { S.key = ""; S.configured = false; saveSettings(); prefs.remove("cfg"); bleAdvRefresh(S.puck, S.key, pendingCount()); Serial.println("Key dropped: the puck is unpaired, any app can set it up."); return; }
  if (c.length() > 1) { Serial.println("Unknown command. Type h."); return; }
  switch (tolower(c[0])) {
    case 'h': help(); break;
    case 's': printStatus(); break;
    case 'q': statusPaused = !statusPaused; Serial.println(statusPaused ? "Status line paused (q again to resume)." : "Status line back on."); break;
    case 'i': report(); break;
    case 'r': recording ? stopRecording("serial") : startRecording(true); break;
    case 'l': forEachTrack([](const String &n, size_t size) { Serial.printf("  %s  %u KB\n", n.c_str(), (unsigned)(size / 1024)); }); if (!nTracks) Serial.println("  no tracks"); break;
    case 'e': Serial.println("To erase every track type the whole word: erase"); break;
    case 'p': pairing ? closePairing("serial") : openPairing(); break;
    case 'x': goToSleep("x typed"); break;
    default: Serial.println("Unknown command. Type h.");
  }
}

// ---------- setup and loop ----------
void setup() {
  pinMode(PIN_LED, OUTPUT); pinMode(PIN_RING, OUTPUT);
  rtc_gpio_deinit((gpio_num_t)PIN_BTN); rtc_gpio_deinit((gpio_num_t)PIN_PAD);
  pinMode(PIN_BTN, INPUT_PULLUP);
  const esp_sleep_wakeup_cause_t cause = esp_sleep_get_wakeup_cause();
  const bool woken = cause == ESP_SLEEP_WAKEUP_EXT0 || cause == ESP_SLEEP_WAKEUP_EXT1;
  if (cause == ESP_SLEEP_WAKEUP_EXT0) {
    const uint32_t t = millis();
    while (digitalRead(PIN_BTN) == LOW && millis() - t < WAKE_HOLD_MS) delay(5);
    if (millis() - t < WAKE_HOLD_MS) { gpsBackToSleep(); armWakeAndSleep(); }     // a knock, not a press
  }
  // the watchdog: if loop() stops coming round (a hung I2C or GPS call), restart instead of sitting there awake
  esp_task_wdt_init(WDT_S, true);
  esp_task_wdt_add(NULL);
  // 80 MHz is plenty for 10 Hz of GPS, 50 Hz of IMU and Bluetooth (the radio needs no more), and saves about 10 mA
  // over the 240 MHz default, all day
  setCpuFrequencyMhz(80);
  leds(true);
  analogReadResolution(12);
  Serial.begin(115200);
  Serial.setTxTimeoutMs(0);                     // a USB host that's attached but not reading must never stall the loop
  const uint32_t t = millis();
  while (!woken && !Serial && millis() - t < 2500) delay(10);

  loadSettings();
  pre = (TrackPoint *)malloc(sizeof(TrackPoint) * PRE_POINTS);
  const esp_reset_reason_t why = esp_reset_reason();
  Serial.printf("\nWakeBack puck %d, firmware %s%s\n", S.puck, FW, woken ? " (woken)" : why == ESP_RST_TASK_WDT || why == ESP_RST_INT_WDT || why == ESP_RST_WDT ? " (RESTARTED BY THE WATCHDOG)" : why == ESP_RST_PANIC ? " (RESTARTED AFTER A CRASH)" : "");
  // A mount that fails once (a brown-out as it woke, say) must not cost the tracks still on the puck: try a few
  // times before deciding the flash really is blank or broken and formatting it.
  for (int i = 0; i < 3 && !fsOk; i++) { fsOk = LittleFS.begin(false); if (!fsOk) delay(200); }
  if (!fsOk) { Serial.println("Storage won't mount: formatting it."); esp_task_wdt_reset(); fsOk = LittleFS.begin(true); }
  esp_task_wdt_reset();
  if (fsOk && !LittleFS.exists(TRK_DIR)) LittleFS.mkdir(TRK_DIR);
  if (fsOk) binEmptyTracks();
  gpsOk = startGps();
  esp_task_wdt_reset();
  imuOk = startImu();
  esp_task_wdt_reset();
  measureFs(); countTracks();
  flashFull = fsOk && fsFree < FLASH_RESERVE;

  // after an over-the-air update the new image runs on probation until a phone gets through to it (see verifyRollbackLater at the top)
  const esp_partition_t *run = esp_ota_get_running_partition();
  esp_ota_img_states_t st;
  if (run && esp_ota_get_state_partition(run, &st) == ESP_OK && st == ESP_OTA_IMG_PENDING_VERIFY) appPendingVerify = true;

  bleStart(S.puck, S.key, pendingCount());      // Bluetooth is how the app talks to the puck: always on while awake
  leds(false);
  lastActive = lastMotion = millis();
  battMv = readMilliVolts(PIN_BATT); onPad = readMilliVolts(PIN_PAD) > 4000;
  report();
  if (!S.key.length()) Serial.println("Not set up yet: any WakeBack app can give this puck its key now (You > Pucks > Set up a puck).");
  help();
}

void loop() {
  static String in; static uint32_t lastStatus = 0;
  while (Serial.available()) {
    const char ch = Serial.read();
    if (ch == '\n' || ch == '\r') { command(in); in = ""; } else if (in.length() < 48) in += ch;
  }
  service();
  // run any command the app sent over Bluetooth, on this task. One that took a while (erasing, a firmware image
  // being checked) leaves the IMU unread: that silence isn't the IMU's fault, so the rest watchdog starts counting
  // again from here.
  if (blePoll()) lastRestSample = lastImuEvent = millis();
  const uint32_t m = millis();
  if (m - lastStatus >= 5000 && Serial && !statusPaused) { lastStatus = m; printStatus(); }
  delay(2);
}
