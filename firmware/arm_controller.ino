/*
 * Robot Arm Firmware v11 -  direct PCA channel controller
 * Arduino IDE target: ESP32 Dev Module (Espressif Arduino-ESP32 core)
 *
 * User-confirmed wiring: base, shoulder, elbow, wrist rotation, wrist tilt,
 * gripper on PCA CH0..CH5 respectively.
 *
 * الفكرة: البورد هي اللي بتتحكم في الحركة (مش البايثون).
 *  - SET اليدوي يكتب زاوية CH مباشرةً؛ POSE الآلي يحدّث الحركة تدريجيًا.
 *  - POSE يزامن حركة القنوات، وSTOP يثبت الهدف عند آخر زاوية مرسلة.
 *  - التمكين الجماعي متدرج دون حجب قراءة الأوامر.
 *  - DIS يحرر إشارة PWM؛ أشرطة Python ترسل الزاوية مباشرة إلى القناة المقابلة.
 *  - إعدادات المعايرة بتتحفظ في الفلاش (SAVE).
 *
 * Library: "Adafruit PWM Servo Driver Library"
 * Wiring : SDA=GPIO21, SCL=GPIO22, PCA9685 V+ من مصدر 5-6V منفصل (5A+) + كاباسيتور 2200uF
 *          و GND مشترك مع الـ ESP32. ماتغذيش السيرفوهات من USB ولا من 5V بتاعة الـ ESP32.
 *
 * Protocol (سطر نصي ينتهي بـ \n):
 *   HELLO | PING | GET | CFG? | SAVE | LOAD | RESET
 *   EN [CHn] | DIS [CHn]      تشغيل/تحرير torque (بدون قناة = الكل)
 *   SET,id,CHn,angle,speed    زاوية هدف وسرعة بالدرجة/ثانية
 *   POSE,id,ms,CH0=x,...      حركة مسماة القنوات بتأكيدات مرتبطة بالطلب
 *   HOME [ms]                 رجوع للوضع الابتدائي
 *   STOP                      فرملة ناعمة
 *   SPEED pct                 5..100
 *   CFG CHn us0 us180 lo hi home inv vmax acc
 *   Every CHn command controls that exact PCA9685 output; no axis remapping.
 */
#include <Arduino.h>
#include <math.h>
#include <Wire.h>
#include <Preferences.h>
#include <Adafruit_PWMServoDriver.h>

// ------------------------------------------------------------------ hardware
static constexpr uint8_t  PCA_ADDR   = 0x40;
static constexpr uint32_t PCA_OSC_HZ = 25000000;  // PCA9685 internal oscillator: 25 MHz nominal
static constexpr uint16_t SERVO_HZ   = 50;
static constexpr int8_t   PCA_OE_PIN = -1;        // اختياري: وصّل pin OE (active LOW) بـ GPIO وحط رقمه هنا
static constexpr uint32_t USB_BAUD   = 115200;
static constexpr uint8_t  N_AXES     = 6;
static constexpr uint8_t  FW_VERSION = 11;
static constexpr uint32_t TICK_US    = 5000;      // responsive loop; servo PWM remains at 50Hz
static constexpr uint32_t STATUS_MOVING_MS = 100; // 10Hz status avoids flooding serial clients
static constexpr uint32_t ENABLE_STAGGER_MS = 150;
static constexpr uint32_t MAGIC      = 0x41524D04;
static constexpr uint16_t STEP_MS    = 15;        // legacy controller's one-degree step period

// ------------------------------------------------------------------ config
struct AxisCfg {
  uint16_t usAt0;     // نبضة عند 0 درجة
  uint16_t usAt180;   // نبضة عند 180 درجة
  float    angleMin;  // حدود برمجية
  float    angleMax;
  float    home;
  uint8_t  invert;
  float    vMax;      // deg/s
  float    aMax;      // deg/s^2
};

static const AxisCfg DEFAULTS[N_AXES] = {
  // us0 us180 min max home inv vMax aMax; array index is PCA CH index
  {600, 2400, 0, 180,  90, 0, 60, 150},
  {600, 2400, 0, 180, 180, 0, 40, 100},
  {600, 2400, 0, 180, 180, 0, 45, 120},
  {600, 2400, 0, 180,  90, 0, 60, 150},
  {600, 2400, 0, 180,  80, 0, 60, 150},
  {600, 2400, 0, 180,  90, 0, 60, 150},
};

struct Stored { uint32_t magic; AxisCfg axes[N_AXES]; };

struct AxisState {
  float pos = 90, vel = 0, target = 90;
  bool  enabled = false;
  uint32_t lastStepMs = 0;
  uint32_t stepIntervalMs = STEP_MS;
  int32_t lastTicks = -1;
};

static AxisCfg cfg[N_AXES];
static AxisState st[N_AXES];
static Adafruit_PWMServoDriver pca(PCA_ADDR, Wire);
static bool  pcaFound = false;
static bool  enableQueueActive = false;
static uint8_t enableQueueMask = 0;
static uint32_t nextEnableMs = 0;
static float tickUs = 4.889f;      // طول tick الحقيقي للـ PCA (بيتحسب في setup)
static float speedScale = 1.0f;
static bool  wasMoving = false;
static uint32_t activeMoveId = 0;
static HardwareSerial ArmUart(1);
static Stream *replyStream = &Serial;
static bool activeMoveFramed = false;
static uint32_t lastTickUs = 0, lastStatusMs = 0;
static char  lineBuf[128];
static size_t lineLen = 0;

// ------------------------------------------------------------------ helpers
static float clampf(float v, float lo, float hi) { return v < lo ? lo : (v > hi ? hi : v); }
static bool  isSkip(float v) { return v != v; }   // NAN = تجاهل المحور ده

static float angleToUs(const AxisCfg &c, float angle) {
  if (c.invert) angle = 180.0f - angle;
  return c.usAt0 + (float)(c.usAt180 - c.usAt0) * (angle / 180.0f);
}

static bool validCfg(const AxisCfg &c) {
  return c.usAt0 >= 400 && c.usAt0 <= 2600 && c.usAt180 >= 400 && c.usAt180 <= 2600 &&
         c.usAt0 != c.usAt180 && c.angleMin >= 0 && c.angleMax <= 180 && c.angleMin < c.angleMax &&
         c.home >= c.angleMin && c.home <= c.angleMax && c.vMax >= 5 && c.vMax <= 400 &&
         c.aMax >= 20 && c.aMax <= 2000;
}

static bool loadCfg() {
  Preferences p;
  if (!p.begin("arm", true)) return false;
  Stored s;
  size_t n = p.getBytes("cfg", &s, sizeof(s));
  p.end();
  if (n != sizeof(s) || s.magic != MAGIC) return false;
  for (uint8_t i = 0; i < N_AXES; ++i) if (!validCfg(s.axes[i])) return false;
  memcpy(cfg, s.axes, sizeof(cfg));
  return true;
}

static bool saveCfg() {
  Preferences p;
  if (!p.begin("arm", false)) return false;
  Stored s; s.magic = MAGIC; memcpy(s.axes, cfg, sizeof(cfg));
  size_t n = p.putBytes("cfg", &s, sizeof(s));
  p.end();
  return n == sizeof(s);
}

static void resetStates() {
  for (uint8_t i = 0; i < N_AXES; ++i) {
    st[i].pos = st[i].target = cfg[i].home;
    st[i].vel = 0;
    st[i].lastStepMs = 0;
    st[i].stepIntervalMs = STEP_MS;
  }
}

static void err(const char *why) { replyStream->print("ERR "); replyStream->println(why); }

// ------------------------------------------------------------------ PCA output
static void outputsEnabled(bool on) {
  if (PCA_OE_PIN >= 0) digitalWrite(PCA_OE_PIN, on ? LOW : HIGH);
}

static void writeAxis(uint8_t i, bool force = false) {
  if (!st[i].enabled || !pcaFound) return;
  int32_t ticks = lroundf(angleToUs(cfg[i], st[i].pos) / tickUs);
  if (!force && ticks == st[i].lastTicks) return;   // ما نبعتش نفس القيمة تاني
  st[i].lastTicks = ticks;
  pca.setPWM(i, 0, (uint16_t)ticks);
}

static void enableAxis(uint8_t i) {
  if (st[i].enabled || !pcaFound) return;
  outputsEnabled(true);
  st[i].enabled = true;
  st[i].lastTicks = -1;
  writeAxis(i, true);
}

static void disableAxis(uint8_t i) {
  st[i].enabled = false;
  st[i].lastTicks = -1;
  if (pcaFound) pca.setPWM(i, 0, 4096);   // full OFF
  bool any = false;
  for (uint8_t k = 0; k < N_AXES; ++k) any |= st[k].enabled;
  if (!any) outputsEnabled(false);
}

static void printStatus();

static void serviceEnableQueue(uint32_t nowMs) {
  if (!enableQueueActive || nowMs < nextEnableMs) return;
  for (uint8_t i = 0; i < N_AXES; ++i) {
    if (!(enableQueueMask & (1U << i))) continue;
    enableQueueMask &= (uint8_t)~(1U << i);
    enableAxis(i);
    nextEnableMs = nowMs + ENABLE_STAGGER_MS;
    if (!enableQueueMask) {
      enableQueueActive = false;
      replyStream->println("OK EN");
      printStatus();
    }
    return;
  }
  enableQueueActive = false;
  replyStream->println("OK EN");
  printStatus();
}

// ------------------------------------------------------------------ motion engine
static bool axisMoving(const AxisState &s) {
  return fabsf(s.target - s.pos) >= 0.05f;
}

static void updateAxis(uint8_t i, uint32_t nowMs) {
  AxisState &s = st[i];
  if (!s.enabled || !axisMoving(s) || nowMs - s.lastStepMs < s.stepIntervalMs) return;
  float delta = s.target - s.pos;
  s.pos += copysignf(fminf(1.0f, fabsf(delta)), delta);
  if (fabsf(s.target - s.pos) < 0.05f) s.pos = s.target;
  s.lastStepMs = nowMs;
}

static void printStatus() {
  uint8_t mask = 0; bool mv = false;
  for (uint8_t i = 0; i < N_AXES; ++i) { if (st[i].enabled) mask |= (1 << i); mv |= axisMoving(st[i]); }
  replyStream->print("S "); replyStream->print((int)mask); replyStream->print(' '); replyStream->print(mv ? 1 : 0);
  for (uint8_t i = 0; i < N_AXES; ++i) { replyStream->print(' '); replyStream->print(st[i].pos, 1); }
  replyStream->println();
}

static uint8_t enabledMask() {
  uint8_t mask = 0;
  for (uint8_t i = 0; i < N_AXES; ++i) if (st[i].enabled) mask |= (1 << i);
  return mask;
}

static void printReady() {
  replyStream->print("READY fw="); replyStream->print(FW_VERSION);
  replyStream->print(" axes="); replyStream->print(N_AXES);
  replyStream->print(" pca="); replyStream->print(pcaFound ? 1 : 0);
  replyStream->print(" enabled="); replyStream->println((int)enabledMask());
}

static void controlTick(uint32_t nowMs) {
  serviceEnableQueue(nowMs);
  bool moving = false;
  for (uint8_t i = 0; i < N_AXES; ++i) {
    updateAxis(i, nowMs);
    moving |= axisMoving(st[i]);
    writeAxis(i);
  }
  bool finished = wasMoving && !moving;
  if (finished) {
    if (activeMoveFramed) { replyStream->print("DONE,"); replyStream->println(activeMoveId); }
    else { replyStream->print("DONE "); replyStream->println(activeMoveId); }
  }
  wasMoving = moving;
  if (finished || nowMs - lastStatusMs >= (moving ? STATUS_MOVING_MS : 1000UL)) {
    lastStatusMs = nowMs;
    printStatus();
  }
}

static void softStop() {
  for (uint8_t i = 0; i < N_AXES; ++i) {
    AxisState &s = st[i];
    s.target = s.pos;
    s.lastStepMs = millis();
  }
}

// ------------------------------------------------------------------ commands
static int parseChannel(const char *token) {
  if (!token || strlen(token) != 3 || toupper((unsigned char)token[0]) != 'C' ||
      toupper((unsigned char)token[1]) != 'H' || token[2] < '0' || token[2] > '5') return -1;
  return token[2] - '0';
}

static bool parseFloatToken(const char *token, float &value) {
  if (!token || !*token) return false;
  char *end = nullptr;
  value = strtof(token, &end);
  return end != token && *end == '\0' && isfinite(value);
}

static bool parseLongToken(const char *token, long &value) {
  if (!token || !*token) return false;
  char *end = nullptr;
  value = strtol(token, &end, 10);
  return end != token && *end == '\0';
}

static bool targetInRange(uint8_t i, float target) {
  return isfinite(target) && target >= cfg[i].angleMin && target <= cfg[i].angleMax;
}

static void printCfg(uint8_t i) {
  const AxisCfg &c = cfg[i];
  replyStream->print("CFG CH"); replyStream->print(i);
  replyStream->print(' '); replyStream->print(c.usAt0); replyStream->print(' '); replyStream->print(c.usAt180);
  replyStream->print(' '); replyStream->print(c.angleMin, 1); replyStream->print(' '); replyStream->print(c.angleMax, 1);
  replyStream->print(' '); replyStream->print(c.home, 1); replyStream->print(' '); replyStream->print(c.invert);
  replyStream->print(' '); replyStream->print(c.vMax, 1); replyStream->print(' '); replyStream->println(c.aMax, 1);
}

// حركة متزامنة: tgt[i] أو NAN لتجاهل المحور. بتطوّل المدة تلقائياً لو السرعة المطلوبة أعلى من المسموح.
static bool startSyncMove(const float *tgt, float reqMs, uint32_t commandId = 0, bool framed = false) {
  float maxDelta = 0;
  bool any = false;
  uint32_t actualDuration = 0;
  uint32_t nowMs = millis();
  for (uint8_t i = 0; i < N_AXES; ++i) {
    if (isSkip(tgt[i])) continue;
    any = true;
    if (!st[i].enabled) { err("NOT_ENABLED"); return false; }
    float d = fabsf(clampf(tgt[i], cfg[i].angleMin, cfg[i].angleMax) - st[i].pos);
    maxDelta = fmaxf(maxDelta, d);
  }
  if (!any) { err("ARGS"); return false; }
  if (maxDelta < 0.05f) {
    if (framed) {
      replyStream->print("ACK,"); replyStream->print(commandId); replyStream->println(",POSE,0");
      replyStream->print("DONE,"); replyStream->println(commandId);
    } else {
      replyStream->println("OK MOVE 0"); replyStream->println("DONE 0");
    }
    return true;
  }
  float dur = fmaxf(reqMs, maxDelta * (float)STEP_MS / speedScale);
  for (uint8_t i = 0; i < N_AXES; ++i) {
    if (isSkip(tgt[i])) continue;
    float delta = fabsf(clampf(tgt[i], cfg[i].angleMin, cfg[i].angleMax) - st[i].pos);
    float rateLimitMs = 1000.0f / fmaxf(5.0f, cfg[i].vMax * speedScale);
    // updateAxis emits at most one degree per interval, so sub-degree moves
    // still need one full interval. Dividing by delta made tiny moves wait
    // many times longer than the ACK/DONE deadline reported to the client.
    uint32_t steps = delta < 0.05f ? 0U : (uint32_t)ceilf(delta);
    uint32_t interval = steps == 0 ? STEP_MS :
        (uint32_t)ceilf(fmaxf(rateLimitMs, dur / (float)steps));
    st[i].stepIntervalMs = interval;
    st[i].lastStepMs = nowMs;
    st[i].target = clampf(tgt[i], cfg[i].angleMin, cfg[i].angleMax);
    uint32_t axisDuration = steps * interval;
    if (axisDuration > actualDuration) actualDuration = axisDuration;
  }
  wasMoving = true;
  activeMoveId = commandId;
  activeMoveFramed = framed;
  if (framed) {
    replyStream->print("ACK,"); replyStream->print(commandId); replyStream->print(",POSE,"); replyStream->println(actualDuration);
  } else {
    replyStream->print("OK MOVE "); replyStream->println(actualDuration);
  }
  return true;
}

// One command names its PCA output; no logical-axis/channel lookup exists.
static bool handleFramedCommand(char *line) {
  if (!strchr(line, ',')) return false;
  char *save = nullptr;
  char *cmd = strtok_r(line, ",", &save);
  if (!cmd) return false;
  for (char *p = cmd; *p; ++p) *p = toupper((unsigned char)*p);
  char *fields[10]; uint8_t count = 0;
  while (count < 10 && (fields[count] = strtok_r(nullptr, ",", &save))) ++count;

  long parsedId;
  if (!strcmp(cmd, "SET")) {
    float target;
    float speedDegPerSec;
    int channel = count == 4 ? parseChannel(fields[1]) : -1;
    if (count != 4 || !parseLongToken(fields[0], parsedId) || parsedId < 1 ||
        parsedId > 2000000000L || channel < 0 || !parseFloatToken(fields[2], target) ||
        !parseFloatToken(fields[3], speedDegPerSec) || speedDegPerSec < 0 || speedDegPerSec > 100) {
      err("FRAME"); return true;
    }
    if (!targetInRange((uint8_t)channel, target)) { err("RANGE"); return true; }
    AxisState &servo = st[channel];
    servo.target = speedDegPerSec == 0.0f ? servo.pos : target;
    servo.stepIntervalMs = speedDegPerSec == 0.0f ? STEP_MS :
        (uint32_t)ceilf(1000.0f / speedDegPerSec);
    servo.lastStepMs = millis();
    if (servo.enabled) {
      wasMoving = true;
      servo.vel = 0;
    } else {
      servo.pos = target; // cache the angle while PWM is off
      servo.vel = 0;
    }
    activeMoveId = (uint32_t)parsedId;
    activeMoveFramed = true;
    replyStream->print("ACK,"); replyStream->print(parsedId); replyStream->print(",SET,CH");
    replyStream->print(channel); replyStream->print(','); replyStream->println(st[channel].target, 1);
    return true;
  }

  if (!strcmp(cmd, "POSE")) {
    float requestedMs;
    if (count != 8 || !parseLongToken(fields[0], parsedId) || parsedId < 1 ||
        parsedId > 2000000000L || !parseFloatToken(fields[1], requestedMs) ||
        requestedMs < 0 || requestedMs > 120000) {
      err("FRAME"); return true;
    }
    float target[N_AXES]; bool seen[N_AXES] = {false, false, false, false, false, false};
    for (uint8_t i = 0; i < N_AXES; ++i) target[i] = NAN;
    for (uint8_t k = 0; k < N_AXES; ++k) {
      char *field = fields[k + 2];
      char *equals = strchr(field, '=');
      if (!equals) { err("FRAME"); return true; }
      *equals = '\0';
      int channel = parseChannel(field);
      if (channel < 0 || seen[channel]) { err("CHANNEL"); return true; }
      seen[channel] = true;
      if (!strcmp(equals + 1, "-")) continue;
      if (!parseFloatToken(equals + 1, target[channel]) || !targetInRange((uint8_t)channel, target[channel])) {
        err("RANGE"); return true;
      }
    }
    startSyncMove(target, requestedMs, (uint32_t)parsedId, true);
    return true;
  }

  if (!strcmp(cmd, "STOP")) {
    if (count != 1 || !parseLongToken(fields[0], parsedId) || parsedId < 1 || parsedId > 2000000000L) {
      err("FRAME"); return true;
    }
    softStop();
    replyStream->print("ACK,"); replyStream->print(parsedId); replyStream->println(",STOP");
    return true;
  }
  return false;
}

static void handleLine(char *line, Stream &source) {
  replyStream = &source;
  if (handleFramedCommand(line)) return;
  char *save = nullptr;
  char *cmd = strtok_r(line, " \t", &save);
  if (!cmd) return;
  for (char *p = cmd; *p; ++p) *p = toupper((unsigned char)*p);
  char *a[12]; uint8_t n = 0;
  while (n < 12 && (a[n] = strtok_r(nullptr, " \t", &save))) ++n;

  if (!strcmp(cmd, "HELLO")) {
    printReady();
  } else if (!strcmp(cmd, "PING")) {
    replyStream->println("PONG");
  } else if (!strcmp(cmd, "GET")) {
    printStatus();
  } else if (!strcmp(cmd, "HOME")) {
    float requestedMs = 3000.0f;
    if (n > 1 || (n == 1 && (!parseFloatToken(a[0], requestedMs) || requestedMs < 0 || requestedMs > 120000))) {
      err("ARGS"); return;
    }
    float tgt[N_AXES];
    for (uint8_t i = 0; i < N_AXES; ++i) tgt[i] = st[i].enabled ? cfg[i].home : NAN;
    bool any = false;
    for (uint8_t i = 0; i < N_AXES; ++i) any |= !isSkip(tgt[i]);
    if (!any) { err("NOT_ENABLED"); return; }
    startSyncMove(tgt, requestedMs);
  } else if (!strcmp(cmd, "STOP")) {
    softStop();
    replyStream->println("OK STOP");
  } else if (!strcmp(cmd, "EN")) {
    if (!pcaFound) { err("NO_PCA"); return; }
    if (enableQueueActive) { err("BUSY"); return; }
    if (n > 0) {
      int i = parseChannel(a[0]); if (i < 0) { err("ARGS"); return; }
      if (n != 1) { err("ARGS"); return; }
      enableAxis(i);
      replyStream->println("OK EN"); printStatus();
    } else {
      enableQueueMask = 0;
      for (uint8_t i = 0; i < N_AXES; ++i) if (!st[i].enabled) enableQueueMask |= (1U << i);
      enableQueueActive = enableQueueMask != 0;
      nextEnableMs = millis();
      if (!enableQueueActive) { replyStream->println("OK EN"); printStatus(); }
    }
  } else if (!strcmp(cmd, "DIS")) {
    if (enableQueueActive) {
      enableQueueActive = false;
      enableQueueMask = 0;
      err("ENABLE_CANCELLED");
    }
    if (n > 0) {
      int i = parseChannel(a[0]); if (i < 0) { err("ARGS"); return; }
      if (n != 1) { err("ARGS"); return; }
      enableQueueMask &= (uint8_t)~(1U << i);
      disableAxis(i);
    } else {
      enableQueueMask = 0;
      enableQueueActive = false;
      for (uint8_t i = 0; i < N_AXES; ++i) disableAxis(i);
    }
    replyStream->println("OK DIS"); printStatus(); printReady();
  } else if (!strcmp(cmd, "SPEED")) {
    float percent;
    if (n != 1 || !parseFloatToken(a[0], percent)) { err("ARGS"); return; }
    if (percent < 5.0f || percent > 100.0f) { err("RANGE"); return; }
    speedScale = percent / 100.0f;
    replyStream->print("OK SPEED "); replyStream->println((int)lroundf(speedScale * 100));
  } else if (!strcmp(cmd, "CFG?")) {
    for (uint8_t i = 0; i < N_AXES; ++i) printCfg(i);
    replyStream->println("OK CFG?");
  } else if (!strcmp(cmd, "CFG")) {
    int i = n > 0 ? parseChannel(a[0]) : -1;
    if (i < 0 || n != 9) { err("ARGS"); return; }
    if (enableQueueActive) { err("BUSY"); return; }
    if (enabledMask()) { err("ENABLED"); return; }
    AxisCfg c = cfg[i];
    long us0, us180, invert;
    if (!parseLongToken(a[1], us0) || !parseLongToken(a[2], us180) ||
        !parseFloatToken(a[3], c.angleMin) || !parseFloatToken(a[4], c.angleMax) ||
        !parseFloatToken(a[5], c.home) || !parseLongToken(a[6], invert) ||
        !parseFloatToken(a[7], c.vMax) || !parseFloatToken(a[8], c.aMax) ||
        us0 < 0 || us0 > 65535 || us180 < 0 || us180 > 65535 || invert < 0 || invert > 1) {
      err("RANGE"); return;
    }
    c.usAt0 = (uint16_t)us0;          c.usAt180 = (uint16_t)us180;
    c.invert = (uint8_t)invert;
    if (!validCfg(c)) { err("RANGE"); return; }
    cfg[i] = c;
    st[i].target = clampf(st[i].target, c.angleMin, c.angleMax);
    st[i].pos    = clampf(st[i].pos,    c.angleMin, c.angleMax);
    st[i].lastTicks = -1;
    replyStream->print("OK CFG CH"); replyStream->println(i);
  } else if (!strcmp(cmd, "SAVE")) {
    replyStream->println(saveCfg() ? "OK SAVE" : "ERR SAVE");
  } else if (!strcmp(cmd, "LOAD")) {
    if (enabledMask()) { err("ENABLED"); return; }
    if (enableQueueActive) { err("BUSY"); return; }
    if (!loadCfg()) { err("NO_SAVED_CFG"); return; }
    resetStates();
    replyStream->println("OK LOAD");
  } else if (!strcmp(cmd, "RESET")) {
    if (enableQueueActive) { err("BUSY"); return; }
    for (uint8_t i = 0; i < N_AXES; ++i) {
      if (st[i].enabled) { err("ENABLED"); return; }
    }
    memcpy(cfg, DEFAULTS, sizeof(cfg));
    resetStates();
    replyStream->println(saveCfg() ? "OK RESET" : "ERR SAVE");
  } else {
    err("UNKNOWN");
  }
}

static void readSerial() {
  while (Serial.available()) {
    char ch = (char)Serial.read();
    if (ch == '\n' || ch == '\r') {
      if (lineLen) { lineBuf[lineLen] = '\0'; lineLen = 0; handleLine(lineBuf, Serial); }
    } else if (lineLen < sizeof(lineBuf) - 1) {
      lineBuf[lineLen++] = ch;
    } else {
      lineLen = 0;            // سطر طويل غلط: ارميه
      err("LINE_TOO_LONG");
    }
  }
}

// ------------------------------------------------------------------ setup / loop
static char armLineBuf[192];
static size_t armLineLen = 0;
static void readArmSerial() {
  while (ArmUart.available()) {
    char ch = (char)ArmUart.read();
    if (ch == '\r') continue;
    if (ch == '\n') {
      if (armLineLen) { armLineBuf[armLineLen] = '\0'; armLineLen = 0; handleLine(armLineBuf, ArmUart); }
    } else if (armLineLen + 1 < sizeof(armLineBuf)) {
      armLineBuf[armLineLen++] = ch;
    } else { armLineLen = 0; }
  }
}
void setup() {
  Serial.setRxBufferSize(512);
  Serial.begin(USB_BAUD);
  ArmUart.setRxBufferSize(512);
  ArmUart.setTxBufferSize(512);
  ArmUart.begin(115200, SERIAL_8N1, 16, 17);
  if (PCA_OE_PIN >= 0) { pinMode(PCA_OE_PIN, OUTPUT); outputsEnabled(false); }  // مفيش إشارة وقت الإقلاع

  memcpy(cfg, DEFAULTS, sizeof(cfg));
  loadCfg();
  resetStates();

  Wire.begin(21, 22);
  Wire.setClock(400000);
  Wire.setTimeOut(20);
  Wire.beginTransmission(PCA_ADDR);
  pcaFound = (Wire.endTransmission() == 0);
  if (pcaFound) {
    pca.begin();
    pca.setOutputMode(true);
    pca.setOscillatorFrequency(PCA_OSC_HZ);
    pca.setPWMFreq(SERVO_HZ);
    float presc = floorf((float)PCA_OSC_HZ / (4096.0f * SERVO_HZ) + 0.5f);
    tickUs = presc * 1e6f / (float)PCA_OSC_HZ;
    for (uint8_t i = 0; i < N_AXES; ++i) pca.setPWM(i, 0, 4096);  // كله OFF
    delay(10);
  }
  printReady();
  lastTickUs = micros();
}

void loop() {
  readSerial();
  readArmSerial();
  uint32_t nowUs = micros();
  uint32_t elapsed = nowUs - lastTickUs;
  if (elapsed >= TICK_US) {
    lastTickUs = nowUs;
    controlTick(millis());
  }
}


