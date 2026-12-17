/*
 * Chess Arm ESP32 bridge + 16x2 I2C game panel.
 * Board: classic ESP32 Dev Module; camera: separate AI Thinker ESP32-CAM.
 *
 * USB to PC: 460800 baud. ESP-CAM UART: 460800 baud, 3.3 V logic.
 * ESP-CAM U0T/GPIO1 -> bridge RX GPIO16 (Serial2).
 * ESP-CAM U0R/GPIO3 <- bridge TX GPIO17 (Serial2).
 * Arm UART1: bridge GPIO25 TX -> arm GPIO16 RX; bridge GPIO26 RX <- arm GPIO17 TX.
 * Share GND; power the ESP-CAM from a stable 5 V source.
 *
 * LCD I2C default: SDA=21, SCL=22, address 0x27.
 * Buttons: GPIO32=REFRESH/CHECK, GPIO33=PLAY/STOP; buttons connect to GND.
 * Use a bidirectional I2C level shifter for a 5 V LCD backpack.
 *
 * PC protocol: PING -> EACK,1; D|line1|line2 updates the LCD; CAPTURE is
 * forwarded to the ESP-CAM. Each JPEG is buffered and CRC-checked before
 * the complete packet is sent over USB. Physical buttons are emitted between camera packets as
 * BUTTON|REFRESH_CHECK or BUTTON|PLAY_STOP.
 */

#include <Arduino.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <Wire.h>

static constexpr uint32_t USB_BAUD = 460800;
static constexpr uint32_t CAMERA_BAUD = 460800;
static constexpr uint32_t CAMERA_ATTEMPT_TIMEOUT_MS = 8000;
// One short, bounded readiness transaction. The host controls when the probe
// starts; opening USB must not make PING trigger a second hidden probe.
static constexpr uint32_t CAMERA_PROBE_TIMEOUT_MS = 2500;
static constexpr uint32_t CAMERA_PROBE_PING_INTERVAL_MS = 500;
static constexpr uint8_t CAMERA_PROBE_MAX_PINGS = 3;
static constexpr uint32_t MAX_CAMERA_JPEG_SIZE = 1200000;
static constexpr uint32_t MAX_BUFFERED_JPEG_SIZE = 128 * 1024;
static constexpr uint8_t CAPTURE_ATTEMPTS = 3;
static constexpr uint8_t CAMERA_RX_PIN = 16;
static constexpr uint8_t CAMERA_TX_PIN = 17;
// Spare hardware UART for the arm controller. GPIO25=TX, GPIO26=RX.
static constexpr uint32_t ARM_BAUD = 115200;
static constexpr uint8_t ARM_RX_PIN = 26;
static constexpr uint8_t ARM_TX_PIN = 25;
static constexpr uint8_t LCD_ADDRESS = 0x27;
static constexpr uint8_t LCD_COLUMNS = 16;
static constexpr uint8_t LCD_ROWS = 2;
// Common PCF8574 LCD backpack mapping: P0=RS, P1=RW, P2=EN, P3=backlight,
// P4..P7=D4..D7. Change these if the backpack uses a different mapping.
static constexpr uint8_t LCD_RS = 0x01;
static constexpr uint8_t LCD_EN = 0x04;
static constexpr uint8_t LCD_BACKLIGHT = 0x08;
static constexpr uint8_t BUTTON_REFRESH_CHECK_PIN = 32;
static constexpr uint8_t BUTTON_PLAY_STOP_PIN = 33;
static constexpr uint32_t DEBOUNCE_MS = 35;

static char commandBuffer[256];
static size_t commandLength = 0;
static char armLineBuffer[192];
static size_t armLineLength = 0;
static uint8_t queuedRefreshCheck = 0;
static uint8_t queuedPlayStop = 0;
static bool captureInProgress = false;
static bool hostConnected = false;
static bool cameraReady = false;
static bool startupCameraProbeAttempted = false;
static bool startupCameraCheckComplete = false;
static uint32_t nextStartupCameraProbe = 2500;
static bool cameraProbeActive = false;
static bool cameraProbeReportHost = false;
static uint32_t cameraProbeDeadline = 0;
static uint32_t cameraProbeNextPing = 0;
static uint32_t cameraProbePings = 0;
static uint32_t cameraProbeBytes = 0;
static int cameraProbeLastByte = -1;
static char cameraProbeLine[96];
static size_t cameraProbeLineLength = 0;
static char cameraProbeLastError[72] = "no response";
static bool armReady = false;
static bool armPingPending = false;
static uint32_t armPingSentAt = 0;
static uint32_t nextArmPing = 2500;
static bool startupArmProbeStarted = false;
static bool startupArmCheckComplete = false;
static bool armEnablePending = false;
static bool armAutoEnablePending = false;
static bool armAutoEnableDone = false;
static bool armMotorsEnabled = false;
static uint32_t armEnableSentAt = 0;
static uint32_t nextArmEnableTry = 0;
static uint32_t lastArmHostCommandAt = 0;
static bool startupWaitScreenShown = false;
static uint32_t startupWaitScreenAt = 0;
static uint32_t successfulFrames = 0;
static uint32_t failedFrames = 0;
static uint32_t retriedFrames = 0;
static uint32_t lastFrameBytes = 0;
static uint32_t lastFrameDurationMs = 0;

struct ButtonState {
  uint8_t pin;
  const char *name;
  int lastReading;
  int stableState;
  uint32_t changedAt;
};

static ButtonState refreshCheckButton{BUTTON_REFRESH_CHECK_PIN, "REFRESH_CHECK", HIGH, HIGH, 0};
static ButtonState playStopButton{BUTTON_PLAY_STOP_PIN, "PLAY_STOP", HIGH, HIGH, 0};

static void lcdExpanderWrite(uint8_t value) {
  Wire.beginTransmission(LCD_ADDRESS);
  Wire.write(value | LCD_BACKLIGHT);
  Wire.endTransmission();
}

static void lcdPulseEnable(uint8_t value) {
  lcdExpanderWrite(value | LCD_EN);
  delayMicroseconds(1);
  lcdExpanderWrite(value & static_cast<uint8_t>(~LCD_EN));
  delayMicroseconds(50);
}

static void lcdWrite4Bits(uint8_t value) {
  lcdExpanderWrite(value);
  lcdPulseEnable(value);
}

static void lcdSend(uint8_t value, uint8_t mode) {
  const uint8_t high = (value & 0xF0) | mode;
  const uint8_t low = ((value << 4) & 0xF0) | mode;
  lcdWrite4Bits(high);
  lcdWrite4Bits(low);
}

static void lcdCommand(uint8_t command) {
  lcdSend(command, 0);
  if (command == 0x01 || command == 0x02) delay(2);
}

static void lcdWriteChar(uint8_t value) {
  lcdSend(value, LCD_RS);
}

static void lcdBegin() {
  delay(50);
  lcdExpanderWrite(LCD_BACKLIGHT);
  delay(1000);
  lcdWrite4Bits(0x30);
  delay(5);
  lcdWrite4Bits(0x30);
  delayMicroseconds(150);
  lcdWrite4Bits(0x30);
  lcdWrite4Bits(0x20);
  lcdCommand(0x28);  // 4-bit, 2-line, 5x8 font
  lcdCommand(0x0C);  // display on, cursor off
  lcdCommand(0x06);  // increment cursor
  lcdCommand(0x01);  // clear display
}

static void showRow(uint8_t row, const char *text) {
  static const uint8_t rowOffsets[LCD_ROWS] = {0x00, 0x40};
  if (row >= LCD_ROWS) return;
  lcdCommand(static_cast<uint8_t>(0x80 | rowOffsets[row]));
  uint8_t written = 0;
  while (*text && written < LCD_COLUMNS) {
    const unsigned char value = static_cast<unsigned char>(*text++);
    lcdWriteChar(value >= 32 && value <= 126 ? value : ' ');
    ++written;
  }
  while (written++ < LCD_COLUMNS) {
    lcdWriteChar(' ');
  }
}

static void showText(char *payload) {
  char *separator = strchr(payload, '|');
  if (separator == nullptr) {
    showRow(0, payload);
    showRow(1, "");
    return;
  }
  *separator = '\0';
  showRow(0, payload);
  showRow(1, separator + 1);
}

static void debugLine(const char *stage, const char *detail = nullptr) {
  Serial.print("DBG|");
  Serial.print(stage);
  if (detail != nullptr && detail[0] != '\0') {
    Serial.print('|');
    Serial.print(detail);
  }
  Serial.println();
}

static void showStage(const char *row1, const char *row2, const char *stage, const char *detail = nullptr) {
  showRow(0, row1);
  showRow(1, row2);
  debugLine(stage, detail);
}

static void showStartupScreen() {
  showRow(0, "GETTING READY");
  showRow(1, "PLEASE WAIT...");
}

static void scheduleWaitingForSystem() {
  startupWaitScreenShown = false;
  startupWaitScreenAt = millis() + 1000;
}

static void finishStartupArmCheck() {
  if (!startupArmCheckComplete) {
    startupArmCheckComplete = true;
    nextStartupCameraProbe = millis() + 900;
  }
  if (startupCameraCheckComplete && !hostConnected) scheduleWaitingForSystem();
}

static void showWaitingForSystem() {
  showStage("WAITING FOR", "RASPBERRY PI", "WAITING_FOR_SYSTEM");
  startupWaitScreenShown = true;
}

static void emitButton(const char *name) {
  Serial.print("BUTTON|");
  Serial.println(name);
}

static void flushButtons() {
  while (queuedRefreshCheck > 0) {
    emitButton("REFRESH_CHECK");
    --queuedRefreshCheck;
  }
  while (queuedPlayStop > 0) {
    emitButton("PLAY_STOP");
    --queuedPlayStop;
  }
  Serial.flush();
}

static void pollButton(ButtonState &button) {
  const int reading = digitalRead(button.pin);
  const uint32_t now = millis();
  if (reading != button.lastReading) {
    button.lastReading = reading;
    button.changedAt = now;
  }
  if (now - button.changedAt >= DEBOUNCE_MS && reading != button.stableState) {
    button.stableState = reading;
    if (button.stableState == LOW) {
      if (captureInProgress) {
        if (button.pin == BUTTON_REFRESH_CHECK_PIN && queuedRefreshCheck < 8) ++queuedRefreshCheck;
        if (button.pin == BUTTON_PLAY_STOP_PIN && queuedPlayStop < 8) ++queuedPlayStop;
      } else {
        emitButton(button.name);
      }
    }
  }
}

static void pollButtons() {
  pollButton(refreshCheckButton);
  pollButton(playStopButton);
}

static bool readCameraBytes(uint8_t *buffer, size_t length, uint32_t timeoutMs) {
  const uint32_t deadline = millis() + timeoutMs;
  size_t received = 0;
  while (received < length && static_cast<int32_t>(millis() - deadline) < 0) {
    const int available = Serial2.available();
    if (available > 0) {
      const size_t count = min(static_cast<size_t>(available), length - received);
      const size_t readCount = Serial2.readBytes(buffer + received, count);
      if (readCount > 0) {
        if (captureInProgress) {
          pollButtons();
        }
        received += readCount;
      }
    } else {
      pollButtons();
      delay(1);
    }
  }
  return received == length;
}

static void sendBridgeError(const char *reason) {
  showStage("BRIDGE ERROR", reason, "ERROR", reason);
  Serial.print("EERR,BRIDGE_");
  Serial.println(reason);
}

static bool discardCameraBytes(uint32_t length, uint32_t timeoutMs) {
  uint8_t scratch[512];
  uint32_t remaining = length;
  const uint32_t deadline = millis() + timeoutMs;
  while (remaining > 0 && static_cast<int32_t>(millis() - deadline) < 0) {
    const size_t chunk = min(static_cast<uint32_t>(sizeof(scratch)), remaining);
    const int available = Serial2.available();
    if (available > 0) {
      const size_t count = min(static_cast<size_t>(available), chunk);
      const size_t received = Serial2.readBytes(scratch, count);
      remaining -= static_cast<uint32_t>(received);
    } else {
      pollButtons();
      delay(1);
    }
  }
  return remaining == 0;
}

static uint32_t cameraTimeRemaining(uint32_t deadline) {
  const int32_t remaining = static_cast<int32_t>(deadline - millis());
  return remaining > 0 ? static_cast<uint32_t>(remaining) : 0;
}

static void clearStaleCameraInput(uint32_t maxWaitMs = 250, uint32_t quietMs = 25) {
  uint32_t discarded = 0;
  uint32_t quietSince = millis();
  const uint32_t stopAt = millis() + maxWaitMs;
  while (static_cast<int32_t>(millis() - stopAt) < 0 && millis() - quietSince < quietMs) {
    while (Serial2.available() > 0) {
      Serial2.read();
      ++discarded;
      quietSince = millis();
    }
    pollButtons();
    delay(1);
  }
  if (discarded > 0) {
    char detail[24];
    snprintf(detail, sizeof(detail), "%lu bytes", static_cast<unsigned long>(discarded));
    debugLine("UART_STALE_DROPPED", detail);
  }
}

static void beginCameraProbe(bool reportToHost) {
  if (!startupCameraProbeAttempted) startupCameraProbeAttempted = true;
  cameraProbeReportHost = cameraProbeReportHost || reportToHost;
  if (cameraProbeActive) return;

  while (Serial2.available() > 0) Serial2.read();
  cameraReady = false;
  cameraProbeActive = true;
  cameraProbeDeadline = millis() + CAMERA_PROBE_TIMEOUT_MS;
  cameraProbeNextPing = 0;
  cameraProbePings = 0;
  cameraProbeBytes = 0;
  cameraProbeLastByte = -1;
  cameraProbeLineLength = 0;
  strncpy(cameraProbeLastError, "no response", sizeof(cameraProbeLastError) - 1);
  cameraProbeLastError[sizeof(cameraProbeLastError) - 1] = '\0';
  debugLine("CAMERA_PROBE_STARTED");
  if (!hostConnected) showStage("CAMERA CHECK", "CHECKING LINK", "CAMERA_PROBE");
}

static void serviceCameraProbe() {
  if (!cameraProbeActive) return;
  const uint32_t now = millis();
  if (cameraProbePings < CAMERA_PROBE_MAX_PINGS &&
      static_cast<int32_t>(now - cameraProbeNextPing) >= 0 &&
      static_cast<int32_t>(now - cameraProbeDeadline) < 0) {
    Serial2.println("PING");
    ++cameraProbePings;
    cameraProbeNextPing = now + CAMERA_PROBE_PING_INTERVAL_MS;
  }

  while (Serial2.available() > 0) {
    const char value = static_cast<char>(Serial2.read());
    ++cameraProbeBytes;
    cameraProbeLastByte = static_cast<uint8_t>(value);
    if (value == '\r') continue;
    if (value != '\n') {
      if (cameraProbeLineLength + 1 < sizeof(cameraProbeLine)) {
        cameraProbeLine[cameraProbeLineLength++] = value;
      } else {
        cameraProbeLineLength = 0;
      }
      continue;
    }

    cameraProbeLine[cameraProbeLineLength] = '\0';
    if (strcmp(cameraProbeLine, "EACK,1") == 0) {
      cameraReady = true;
      cameraProbeActive = false;
      showStage("CAMERA READY", "READY FOR FRAME", "CAMERA_READY");
      if (startupCameraProbeAttempted) startupCameraCheckComplete = true;
      if (startupArmCheckComplete && !hostConnected) scheduleWaitingForSystem();
      if (cameraProbeReportHost) Serial.println("EACK,CAM,1");
      cameraProbeReportHost = false;
      return;
    }
    if (strncmp(cameraProbeLine, "EERR,", 5) == 0) {
      strncpy(cameraProbeLastError, cameraProbeLine, sizeof(cameraProbeLastError) - 1);
      cameraProbeLastError[sizeof(cameraProbeLastError) - 1] = '\0';
    }
    cameraProbeLineLength = 0;
  }

  if (static_cast<int32_t>(millis() - cameraProbeDeadline) >= 0) {
    char diagnostic[96];
    snprintf(diagnostic, sizeof(diagnostic), "pings=%lu rx=%lu last=%02X %s",
        static_cast<unsigned long>(cameraProbePings),
        static_cast<unsigned long>(cameraProbeBytes),
        static_cast<unsigned>(cameraProbeLastByte < 0 ? 0 : cameraProbeLastByte),
        cameraProbeLastError);
    showStage("CAMERA NOT READY", "CHECK UART/POWER", "CAMERA_NOT_READY", diagnostic);
    cameraReady = false;
    cameraProbeActive = false;
    if (startupCameraProbeAttempted) startupCameraCheckComplete = true;
    if (startupArmCheckComplete && !hostConnected) scheduleWaitingForSystem();
    if (cameraProbeReportHost) Serial.println("EERR,CAMERA_NOT_READY");
    cameraProbeReportHost = false;
  }
}

static uint32_t calculateCrc32(const uint8_t *data, size_t length) {
  uint32_t crc = 0xFFFFFFFFUL;
  for (size_t i = 0; i < length; ++i) {
    crc ^= data[i];
    for (uint8_t bit = 0; bit < 8; ++bit) {
      crc = (crc >> 1) ^ ((crc & 1) ? 0xEDB88320UL : 0);
    }
  }
  return crc ^ 0xFFFFFFFFUL;
}

static bool readCameraErrorLine(
    const uint8_t prefix[4], char *errorLine, size_t capacity, uint32_t deadline) {
  if (capacity < 6) return false;
  size_t length = 0;
  bool lineEnded = false;
  memcpy(errorLine, prefix, 4);
  length = 4;
  while (length + 1 < capacity) {
    uint8_t value = 0;
    if (!readCameraBytes(&value, 1, cameraTimeRemaining(deadline))) return false;
    if (value == '\n') {
      lineEnded = true;
      break;
    }
    if (value != '\r') errorLine[length++] = static_cast<char>(value);
  }
  errorLine[length] = '\0';
  return lineEnded && length > 4;
}

static bool receiveOneCameraFrame(
    uint8_t **jpegOut,
    uint32_t *lengthOut,
    uint8_t metadataOut[8],
    char *failure,
    size_t failureCapacity) {
  const uint32_t deadline = millis() + CAMERA_ATTEMPT_TIMEOUT_MS;
  failure[0] = '\0';
  uint8_t prefix[4];
  if (!readCameraBytes(prefix, sizeof(prefix), cameraTimeRemaining(deadline))) {
    strncpy(failure, "CAMERA_TIMEOUT", failureCapacity - 1);
    return false;
  }
  if (memcmp(prefix, "EERR", 4) == 0) {
    showStage("CAMERA ERROR", "READING DETAIL", "CAMERA_ERROR_REPLY");
    if (!readCameraErrorLine(prefix, failure, failureCapacity, deadline)) {
      strncpy(failure, "CAMERA_ERROR_TIMEOUT", failureCapacity - 1);
    }
    return false;
  }
  if (memcmp(prefix, "ECAM", 4) != 0) {
    strncpy(failure, "BAD_CAMERA_HEADER", failureCapacity - 1);
    return false;
  }
  debugLine("CAMERA_HEADER_OK");

  if (!readCameraBytes(metadataOut, 8, cameraTimeRemaining(deadline))) {
    strncpy(failure, "SHORT_HEADER", failureCapacity - 1);
    return false;
  }
  const uint32_t jpegLength =
      (static_cast<uint32_t>(metadataOut[0]) << 24) |
      (static_cast<uint32_t>(metadataOut[1]) << 16) |
      (static_cast<uint32_t>(metadataOut[2]) << 8) |
      static_cast<uint32_t>(metadataOut[3]);
  char lengthDetail[24];
  snprintf(lengthDetail, sizeof(lengthDetail), "%lu bytes", static_cast<unsigned long>(jpegLength));
  debugLine("JPEG_LENGTH", lengthDetail);
  if (jpegLength == 0 || jpegLength > MAX_BUFFERED_JPEG_SIZE) {
    if (jpegLength <= MAX_CAMERA_JPEG_SIZE) {
      discardCameraBytes(jpegLength, cameraTimeRemaining(deadline));
    }
    strncpy(failure, "JPEG_TOO_LARGE", failureCapacity - 1);
    return false;
  }

  char heapDetail[32];
  snprintf(heapDetail, sizeof(heapDetail), "free=%lu", static_cast<unsigned long>(ESP.getFreeHeap()));
  debugLine("HEAP_BEFORE_BUFFER", heapDetail);
  uint8_t *jpeg = static_cast<uint8_t *>(malloc(jpegLength));
  if (jpeg == nullptr) {
    discardCameraBytes(jpegLength, cameraTimeRemaining(deadline));
    strncpy(failure, "NO_FRAME_MEMORY", failureCapacity - 1);
    return false;
  }
  debugLine("JPEG_RX_START", lengthDetail);
  if (!readCameraBytes(jpeg, jpegLength, cameraTimeRemaining(deadline))) {
    free(jpeg);
    strncpy(failure, "INCOMPLETE_CAMERA_FRAME", failureCapacity - 1);
    return false;
  }
  debugLine("JPEG_RX_DONE", lengthDetail);

  const uint32_t expectedCrc =
      (static_cast<uint32_t>(metadataOut[4]) << 24) |
      (static_cast<uint32_t>(metadataOut[5]) << 16) |
      (static_cast<uint32_t>(metadataOut[6]) << 8) |
      static_cast<uint32_t>(metadataOut[7]);
  const uint32_t actualCrc = calculateCrc32(jpeg, jpegLength);
  if (actualCrc != expectedCrc) {
    free(jpeg);
    strncpy(failure, "CAMERA_CRC_MISMATCH", failureCapacity - 1);
    char crcDetail[40];
    snprintf(crcDetail, sizeof(crcDetail), "want=%08lX got=%08lX",
        static_cast<unsigned long>(expectedCrc), static_cast<unsigned long>(actualCrc));
    showStage("CRC FAILED", "RETRYING CAMERA", "CRC_FAIL_RETRY", crcDetail);
    return false;
  }
  debugLine("CRC_OK", lengthDetail);

  *jpegOut = jpeg;
  *lengthOut = jpegLength;
  return true;
}

static void forwardCameraCapture() {
  if (!cameraReady) {
    debugLine("CAPTURE_REJECTED", "CAMERA_NOT_READY");
    Serial.println("EERR,CAMERA_NOT_READY");
    return;
  }
  captureInProgress = true;
  cameraProbeActive = false;
  cameraProbeReportHost = false;
  const uint32_t captureStartedAt = millis();
  char finalFailure[128] = "CAMERA_TIMEOUT";
  for (uint8_t attempt = 0; attempt < CAPTURE_ATTEMPTS; ++attempt) {
    char attemptDetail[24];
    snprintf(attemptDetail, sizeof(attemptDetail), "%u/%u", attempt + 1, CAPTURE_ATTEMPTS);
    clearStaleCameraInput();
    showStage("REQUESTING FRAME", "FROM ESP32-CAM", "CAPTURE_REQUEST", attemptDetail);
    Serial2.println("CAPTURE");
    debugLine("CAPTURE_SENT", attemptDetail);
    uint8_t metadata[8];
    uint8_t *jpeg = nullptr;
    uint32_t jpegLength = 0;
    char failure[128] = "";
    if (receiveOneCameraFrame(&jpeg, &jpegLength, metadata,
                              failure, sizeof(failure))) {
      uint8_t header[12] = {'E', 'C', 'A', 'M'};
      memcpy(header + 4, metadata, sizeof(metadata));
      Serial.write(header, sizeof(header));
      Serial.write(jpeg, jpegLength);
      Serial.flush();
      char sentDetail[24];
      snprintf(sentDetail, sizeof(sentDetail), "%lu bytes", static_cast<unsigned long>(jpegLength));
      debugLine("USB_SEND_DONE", sentDetail);
      ++successfulFrames;
      lastFrameBytes = jpegLength;
      lastFrameDurationMs = millis() - captureStartedAt;
      char stats[128];
      snprintf(stats, sizeof(stats), "ok=%lu fail=%lu retry=%lu bytes=%lu ms=%lu heap=%lu",
          static_cast<unsigned long>(successfulFrames),
          static_cast<unsigned long>(failedFrames),
          static_cast<unsigned long>(retriedFrames),
          static_cast<unsigned long>(lastFrameBytes),
          static_cast<unsigned long>(lastFrameDurationMs),
          static_cast<unsigned long>(ESP.getFreeHeap()));
      debugLine("FRAME_STATS", stats);
      cameraReady = true;
      free(jpeg);
      captureInProgress = false;
      flushButtons();
      return;
    }
    strncpy(finalFailure, failure[0] ? failure : "CAMERA_UNKNOWN", sizeof(finalFailure) - 1);
    finalFailure[sizeof(finalFailure) - 1] = '\0';
    cameraReady = false;
    const bool retryable = strcmp(finalFailure, "JPEG_TOO_LARGE") != 0 &&
                           strcmp(finalFailure, "NO_FRAME_MEMORY") != 0;
    if (!retryable || attempt + 1 >= CAPTURE_ATTEMPTS) break;
    ++retriedFrames;
    debugLine("RETRY_CAPTURE", finalFailure);
    // A failed frame invalidates the cached ready state. Drain any late JPEG
    // tail, ping the camera again, and retry only after it acknowledges.
    clearStaleCameraInput(1000, 100);
    beginCameraProbe(false);
    const uint32_t probeStopAt = millis() + CAMERA_PROBE_TIMEOUT_MS + 250;
    while (cameraProbeActive && static_cast<int32_t>(millis() - probeStopAt) < 0) {
      serviceCameraProbe();
      pollButtons();
      delay(1);
    }
    if (!cameraReady) {
      strncpy(finalFailure, "CAMERA_NOT_READY_AFTER_FRAME_FAILURE", sizeof(finalFailure) - 1);
      finalFailure[sizeof(finalFailure) - 1] = '\0';
      break;
    }
    debugLine("CAMERA_RECOVERED", "retrying frame");
  }
  captureInProgress = false;
  ++failedFrames;
  lastFrameDurationMs = millis() - captureStartedAt;
  if (strncmp(finalFailure, "EERR,", 5) == 0) {
    Serial.println(finalFailure);
    showStage("CAMERA ERROR", "CAPTURE FAILED", "CAPTURE_FAILED", finalFailure);
  } else {
    sendBridgeError(finalFailure);
  }
  char stats[128];
  snprintf(stats, sizeof(stats), "ok=%lu fail=%lu retry=%lu last=%lu ms=%lu heap=%lu",
      static_cast<unsigned long>(successfulFrames),
      static_cast<unsigned long>(failedFrames),
      static_cast<unsigned long>(retriedFrames),
      static_cast<unsigned long>(lastFrameBytes),
      static_cast<unsigned long>(lastFrameDurationMs),
      static_cast<unsigned long>(ESP.getFreeHeap()));
  debugLine("FRAME_STATS", stats);
  Serial.flush();
  flushButtons();
}

static void handleCommand(char *command) {
  if (strcmp(command, "PING") == 0) {
    hostConnected = true;
    showStage("USB CONNECTED", "CHECKING CAMERA", "USB_READY");
    Serial.println("EACK,1");
    // PING only confirms the USB bridge. The host follows with one CAMERA?
    // request, which owns and reports the camera readiness check.
    return;
  }
  if (strcmp(command, "CAMERA?") == 0) {
    hostConnected = true;
    if (cameraReady && !cameraProbeActive) {
      debugLine("CAMERA_READY_CACHED");
      Serial.println("EACK,CAM,1");
      return;
    }
    beginCameraProbe(true);
    return;
  }
  if (strcmp(command, "CAMERA!") == 0) {
    hostConnected = true;
    cameraReady = false;
    beginCameraProbe(true);
    return;
  }
  if (strcmp(command, "CAPTURE") == 0) {
    hostConnected = true;
    if (!cameraReady) {
      debugLine("CAPTURE_REJECTED", "CAMERA_NOT_READY");
      Serial.println("EERR,CAMERA_NOT_READY");
      return;
    }
    forwardCameraCapture();
    return;
  }
  if (strncmp(command, "ARM|", 4) == 0) {
    const char *armCommand = command + 4;
    if (*armCommand == '\0') {
      Serial.println("ARM|ERR EMPTY");
      return;
    }
    lastArmHostCommandAt = millis();
    Serial1.println(armCommand);
    Serial1.flush();
    return;
  }
  if (strncmp(command, "D|", 2) == 0) {
    hostConnected = true;
    showText(command + 2);
  }
}

static void readArmResponses() {
  while (Serial1.available() > 0) {
    const char value = static_cast<char>(Serial1.read());
    if (value == '\r') continue;
    if (value == '\n') {
      armLineBuffer[armLineLength] = '\0';
      if (armLineLength > 0) {
        if (strcmp(armLineBuffer, "PONG") == 0) {
          armPingPending = false;
          if (!armReady) debugLine("ARM_UART_READY", "PONG");
          armReady = true;
          if (!armMotorsEnabled && !armAutoEnablePending) {
            showStage("ARM LINK OK", "ENABLING MOTORS", "ARM_AUTO_ENABLE");
            nextArmEnableTry = millis() + 1200;
          }
        } else if (strcmp(armLineBuffer, "OK EN") == 0) {
          armEnablePending = false;
          armAutoEnablePending = false;
          armMotorsEnabled = true;
          armAutoEnableDone = true;
          showStage("ARM READY", "MOTORS ENABLED", "ARM_MOTORS_ENABLED");
          finishStartupArmCheck();
        } else if (strncmp(armLineBuffer, "ERR ", 4) == 0 && armEnablePending) {
          armEnablePending = false;
          armAutoEnablePending = false;
          nextArmEnableTry = millis() + 5000;
          showStage("ARM ENABLE FAIL", "CHECK ARM POWER", "ARM_ENABLE_ERROR", armLineBuffer);
          finishStartupArmCheck();
        }
      }
      Serial.print("ARM|");
      Serial.println(armLineBuffer);
      armLineLength = 0;
    } else if (armLineLength + 1 < sizeof(armLineBuffer)) {
      armLineBuffer[armLineLength++] = value;
    } else {
      armLineLength = 0;
      Serial.println("ARM|ERR LINE_TOO_LONG");
    }
  }
}

static void serviceArmProbe() {
  const uint32_t now = millis();
  if (!startupArmProbeStarted) {
    if (static_cast<int32_t>(now - nextArmPing) < 0) return;
    startupArmProbeStarted = true;
    showStage("ARM CHECK", "CHECKING LINK", "ARM_PROBE");
    Serial1.println("PING");
    armPingSentAt = now;
    armPingPending = true;
    nextArmPing = now + 10000;
    debugLine("ARM_PING_SENT");
    return;
  }
  if (armEnablePending && now - armEnableSentAt >= 3500) {
    armEnablePending = false;
    armAutoEnablePending = false;
    armMotorsEnabled = false;
    nextArmEnableTry = now + 5000;
    showStage("ARM ENABLE FAIL", "NO EN REPLY", "ARM_ENABLE_TIMEOUT");
    finishStartupArmCheck();
  }
  if (armPingPending && now - armPingSentAt >= 1500) {
    armPingPending = false;
    if (armReady) debugLine("ARM_UART_TIMEOUT", "no reply to PING");
    armReady = false;
    if (!startupArmCheckComplete) {
      showStage("ARM NOT READY", "CHECK UART", "ARM_NOT_READY");
      finishStartupArmCheck();
    }
    nextArmPing = now + 2000;
  }
  if (armReady && !armMotorsEnabled && !armAutoEnablePending && !armAutoEnableDone &&
      static_cast<int32_t>(now - nextArmEnableTry) >= 0 &&
      (lastArmHostCommandAt == 0 || now - lastArmHostCommandAt >= 1200)) {
    Serial1.println("EN");
    armEnablePending = true;
    armAutoEnablePending = true;
    armEnableSentAt = now;
    debugLine("ARM_ENABLE_SENT");
    return;
  }
  if (!armPingPending && static_cast<int32_t>(now - nextArmPing) >= 0) {
    Serial1.println("PING");
    armPingSentAt = now;
    armPingPending = true;
    nextArmPing = now + 10000;
    debugLine("ARM_PING_SENT");
  }
}

static void readHostCommands() {
  while (Serial.available() > 0) {
    const char value = static_cast<char>(Serial.read());
    if (value == '\r') continue;
    if (value == '\n') {
      commandBuffer[commandLength] = '\0';
      handleCommand(commandBuffer);
      commandLength = 0;
      // Let the main loop service arm replies and camera state between USB
      // commands; a queued CAPTURE must not starve the other UART.
      return;
    } else if (commandLength + 1 < sizeof(commandBuffer)) {
      commandBuffer[commandLength++] = value;
    } else {
      commandLength = 0;
    }
  }
}

void setup() {
  pinMode(BUTTON_REFRESH_CHECK_PIN, INPUT_PULLUP);
  pinMode(BUTTON_PLAY_STOP_PIN, INPUT_PULLUP);
  // Start UARTs before the LCD setup so a host PING isn't lost during I2C init.
  Serial.setTxBufferSize(8192);
  Serial.begin(USB_BAUD);
  Serial2.setRxBufferSize(8192);
  Serial2.setTxBufferSize(2048);
  Serial2.begin(CAMERA_BAUD, SERIAL_8N1, CAMERA_RX_PIN, CAMERA_TX_PIN);
  Serial1.setRxBufferSize(2048);
  Serial1.setTxBufferSize(512);
  Serial1.begin(ARM_BAUD, SERIAL_8N1, ARM_RX_PIN, ARM_TX_PIN);
  Wire.begin(21, 22);
  lcdBegin();
  showStartupScreen();
}

void loop() {
  pollButtons();
  readHostCommands();
  readArmResponses();
  // Finish the arm PING/auto-enable first, then make one camera readiness
  // check. If it fails, settle on the waiting screen instead of probing every
  // five seconds; the host can explicitly request another check when needed.
  if (!hostConnected && startupArmCheckComplete && !startupCameraCheckComplete &&
      !cameraReady && !cameraProbeActive &&
      static_cast<int32_t>(millis() - nextStartupCameraProbe) >= 0) {
    startupCameraProbeAttempted = true;
    beginCameraProbe(false);
    nextStartupCameraProbe = millis() + 5000;
  }
  serviceCameraProbe();
  serviceArmProbe();
  if (!hostConnected && startupArmCheckComplete && startupCameraCheckComplete &&
      !startupWaitScreenShown &&
      static_cast<int32_t>(millis() - startupWaitScreenAt) >= 0) {
    showWaitingForSystem();
  }
  delay(1);
}
