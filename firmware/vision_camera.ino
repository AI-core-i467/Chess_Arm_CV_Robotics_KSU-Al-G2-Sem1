/*
 * Chess Arm camera firmware, protocol v1.
 * Target: AI Thinker ESP32-CAM.
 * UART: GPIO1/U0T -> adapter RX, GPIO3/U0R <- adapter TX, shared GND.
 * Use 3.3 V UART logic and a stable 5 V supply for the camera board.
 *
 * Commands are newline-terminated ASCII:
 *   PING\n     -> EACK,1\n
 *   CAPTURE\n -> ECAM + uint32 JPEG length + uint32 CRC32 + JPEG bytes
 * Camera errors are returned as EERR,<reason>\n.
 */

#include "esp_camera.h"
#include <Arduino.h>
#include <esp_log.h>

static constexpr uint32_t UART_BAUD = 460800;
static constexpr uint32_t MAX_JPEG_SIZE = 1200000;
static constexpr char COMMAND_PING[] = "PING";
static constexpr char COMMAND_CAPTURE[] = "CAPTURE";
static constexpr uint8_t FRAME_MAGIC[4] = {'E', 'C', 'A', 'M'};

// AI Thinker ESP32-CAM camera pins.
#define PWDN_GPIO_NUM     32
#define RESET_GPIO_NUM    -1
#define XCLK_GPIO_NUM      0
#define SIOD_GPIO_NUM     26
#define SIOC_GPIO_NUM     27
#define Y9_GPIO_NUM       35
#define Y8_GPIO_NUM       34
#define Y7_GPIO_NUM       39
#define Y6_GPIO_NUM       36
#define Y5_GPIO_NUM       21
#define Y4_GPIO_NUM       19
#define Y3_GPIO_NUM       18
#define Y2_GPIO_NUM        5
#define VSYNC_GPIO_NUM    25
#define HREF_GPIO_NUM     23
#define PCLK_GPIO_NUM     22

static bool cameraReady = false;
static bool imageControlsLocked = false;
static esp_err_t cameraInitError = ESP_FAIL;
static char commandBuffer[24];
static size_t commandLength = 0;

static void sendError(const char *reason, int detail = 0) {
  Serial.printf("EERR,%s,%d\n", reason, detail);
  Serial.flush();
}

static bool initializeCamera() {
  camera_config_t config = {};
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer = LEDC_TIMER_0;
  config.pin_d0 = Y2_GPIO_NUM;
  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;
  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;
  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;
  config.pin_d7 = Y9_GPIO_NUM;
  config.pin_xclk = XCLK_GPIO_NUM;
  config.pin_pclk = PCLK_GPIO_NUM;
  config.pin_vsync = VSYNC_GPIO_NUM;
  config.pin_href = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn = PWDN_GPIO_NUM;
  config.pin_reset = RESET_GPIO_NUM;
  config.xclk_freq_hz = 20000000;
  config.pixel_format = PIXFORMAT_JPEG;
  config.frame_size = FRAMESIZE_VGA;
  config.jpeg_quality = 18;
  config.fb_count = psramFound() ? 2 : 1;
  config.grab_mode = CAMERA_GRAB_LATEST;
  config.fb_location = psramFound() ? CAMERA_FB_IN_PSRAM : CAMERA_FB_IN_DRAM;

  cameraInitError = esp_camera_init(&config);
  cameraReady = cameraInitError == ESP_OK;
  return cameraReady;
}

static uint32_t crc32(const uint8_t *data, size_t length) {
  uint32_t crc = 0xFFFFFFFF;
  for (size_t i = 0; i < length; ++i) {
    crc ^= data[i];
    for (uint8_t bit = 0; bit < 8; ++bit) {
      crc = (crc >> 1) ^ ((crc & 1) ? 0xEDB88320UL : 0);
    }
  }
  return crc ^ 0xFFFFFFFF;
}

static void writeU32BE(uint8_t *out, uint32_t value) {
  out[0] = static_cast<uint8_t>((value >> 24) & 0xFF);
  out[1] = static_cast<uint8_t>((value >> 16) & 0xFF);
  out[2] = static_cast<uint8_t>((value >> 8) & 0xFF);
  out[3] = static_cast<uint8_t>(value & 0xFF);
}

static bool stabilizeAndLockImage() {
  // Give exposure and white balance time to adapt to the actual board lighting.
  for (int i = 0; i < 30; ++i) {
    camera_fb_t *settling = esp_camera_fb_get();
    if (settling == nullptr) {
      return false;
    }
    esp_camera_fb_return(settling);
    delay(40);
  }

  sensor_t *sensor = esp_camera_sensor_get();
  if (sensor == nullptr) {
    return false;
  }
  sensor->set_exposure_ctrl(sensor, 0);
  sensor->set_gain_ctrl(sensor, 0);
  // Keep automatic white balance active so the board colors remain natural.
  // Exposure and analog gain are fixed to keep frame-to-frame brightness stable.
  sensor->set_whitebal(sensor, 1);
  sensor->set_awb_gain(sensor, 1);
  imageControlsLocked = true;
  return true;
}

static void captureAndSend() {
  if (!cameraReady) {
    sendError("CAMERA_INIT", static_cast<int>(cameraInitError));
    return;
  }
  if (!imageControlsLocked && !stabilizeAndLockImage()) {
    sendError("CAMERA_SETTLE");
    return;
  }

  // Drop old DMA buffers so the returned image follows this CAPTURE command.
  for (int i = 0; i < 2; ++i) {
    camera_fb_t *stale = esp_camera_fb_get();
    if (stale == nullptr) {
      sendError("CAMERA_FRAME");
      return;
    }
    esp_camera_fb_return(stale);
  }

  camera_fb_t *frame = esp_camera_fb_get();
  if (frame == nullptr) {
    sendError("CAMERA_FRAME");
    return;
  }
  if (frame->format != PIXFORMAT_JPEG || frame->len == 0 || frame->len > MAX_JPEG_SIZE) {
    const int badLength = static_cast<int>(frame->len);
    esp_camera_fb_return(frame);
    sendError("BAD_JPEG", badLength);
    return;
  }

  uint8_t header[12] = {'E', 'C', 'A', 'M'};
  writeU32BE(header + 4, static_cast<uint32_t>(frame->len));
  writeU32BE(header + 8, crc32(frame->buf, frame->len));
  Serial.write(header, sizeof(header));
  Serial.write(frame->buf, frame->len);
  Serial.flush();
  esp_camera_fb_return(frame);
}

static void handleCommand(const char *command) {
  if (strcmp(command, COMMAND_PING) == 0) {
    if (cameraReady) {
      Serial.println("EACK,1");
    } else {
      Serial.printf("EERR,CAMERA_NOT_READY,%d\n", static_cast<int>(cameraInitError));
    }
    Serial.flush();
    return;
  }
  if (strcmp(command, COMMAND_CAPTURE) == 0) {
    captureAndSend();
  }
}

void setup() {
  Serial.begin(UART_BAUD);
  Serial.setDebugOutput(false);
  esp_log_level_set("*", ESP_LOG_NONE);
  cameraReady = initializeCamera();
  commandLength = 0;
}

void loop() {
  while (Serial.available() > 0) {
    const char value = static_cast<char>(Serial.read());
    if (value == '\r') {
      continue;
    }
    if (value == '\n') {
      commandBuffer[commandLength] = '\0';
      handleCommand(commandBuffer);
      commandLength = 0;
      continue;
    }
    if (commandLength + 1 < sizeof(commandBuffer)) {
      commandBuffer[commandLength++] = value;
    } else {
      commandLength = 0;
    }
  }
  delay(2);
}
