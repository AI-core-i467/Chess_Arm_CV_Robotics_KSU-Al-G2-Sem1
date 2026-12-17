# ESP32-CAM bridge and game panel

The ESP32 DevKit is the computer's single USB serial endpoint. It drives the 16×2 I2C LCD and two buttons, bridges image requests and JPEG data to the AI Thinker ESP32-CAM, and forwards arm-controller commands over a separate UART.

## Firmware

Open [`firmware/game_panel/game_panel.ino`](../firmware/game_panel/game_panel.ino) in Arduino IDE and select the ESP32 Dev Module matching the bridge board. The LCD driver uses Arduino's built-in `Wire` library, so no separate LCD library is required. It expects the common PCF8574 backpack pin mapping P0=RS, P2=Enable, P3=backlight, and P4–P7=D4–D7. The default backpack address is `0x27`; change `LCD_ADDRESS` to `0x3F` if needed. If your LCD backpack has another pin mapping, update the `LCD_*` constants in the sketch.

The ESP32-CAM must have [`firmware/vision_camera/vision_camera.ino`](../firmware/vision_camera/vision_camera.ino) uploaded. The desktop USB link and bridge-to-camera UART run at 460800 baud. The arm UART runs at 115200 baud. The desktop prefixes arm commands with `ARM|`; the bridge forwards them to the arm and returns each reply as `ARM|...`. The host demultiplexer reads the `ECAM` length-prefixed JPEG as binary, then resumes routing text replies, so arm replies remain separate from image bytes. Camera and arm writes share a transaction lock. USB `PING` confirms only the bridge; the app then sends one `CAMERA?` probe. The bridge checks its cached ready state, otherwise sends at most three camera UART PINGs during one 2.5-second probe. If that fails, the app stays connected and waits for the next explicit frame request instead of retrying in a background loop. `CAMERA!` forces one fresh probe after a failed host frame, and `CAPTURE` requests an image. The bridge checks the JPEG CRC32 before sending it to the app.

## Capture diagnostics

At power-up, the LCD keeps `Chess Bot Arm` on the first row and `PLEASE WAIT` on the second, with a rotating arc spinner beside it, until the desktop connects. The first USB `PING` changes the display to `USB CONNECTED / CHECKING CAMERA`; the app's following `CAMERA?` performs the check. During a camera check or capture, the LCD shows the current stage (`CAMERA READY`, `CAMERA NOT READY`, `REQUESTING FRAME`, `RECEIVING JPEG`, `CRC PASSED`, or `BRIDGE ERROR`). The desktop's Vision log receives `DBG|...` records such as `CAMERA_PING_SENT`, `CAMERA_READY`, `CAPTURE_SENT`, `CAMERA_HEADER_OK`, `JPEG_LENGTH`, `JPEG_RX_DONE`, `CRC_OK`, `CRC_FAIL_RETRY`, and `USB_SEND_DONE`. A `CAMERA_NOT_READY` detail includes the number of probes (`pings`), number of bytes read from camera UART (`rx`), and last byte (`last`). A final `EERR,...` message identifies capture, header, memory, or UART failures. These text records are sent outside the binary image packet.

## Wiring

| Connection | ESP32 DevKit bridge |
| --- | --- |
| ESP-CAM U0T / GPIO1 (TX) | GPIO16 / RX2 |
| ESP-CAM U0R / GPIO3 (RX) | GPIO17 / TX2 |
| ESP-CAM GND | Bridge GND |
| Game Control GPIO25 / UART1 TX | Arm ESP32 GPIO16 / UART1 RX |
| Game Control GPIO26 / UART1 RX | Arm ESP32 GPIO17 / UART1 TX |
| Arm ESP32 GND | Bridge GND |
| LCD SDA | GPIO21 through a bidirectional I2C level shifter |
| LCD SCL | GPIO22 through a bidirectional I2C level shifter |
| LCD backpack VCC | 5 V supply |
| LCD backpack GND | Common GND |
| Red REFRESH/CHECK button | GPIO32 to GND |
| PLAY/STOP button | GPIO33 to GND |
| Bridge ESP32 USB | PC USB; 460800 baud |

Power the ESP32-CAM from a stable 5 V source. UART signals are 3.3 V; connect grounds together and cross TX to RX. Do not connect the arm servo supply to the Game Control board. Disconnect the camera UART wires when flashing the camera, and disconnect the arm UART wires when flashing the arm board. GPIO25/26 and GPIO16/17 assume classic ESP32 Dev Module boards and must not be assigned to other hardware. The ESP32 button inputs use internal pull-ups; wire each button between its GPIO and GND.

Many LCD backpacks run their PCF8574 at 5 V and pull SDA/SCL up to that supply. The ESP32 input maximum is 3.6 V, while a PCF8574 at 5 V specifies a high input threshold of 0.7×VDD (3.5 V). Use a bidirectional I2C level shifter between the ESP32 and a 5 V backpack; do not connect 5 V pull-ups directly to ESP32 pins. [Espressif ESP32 datasheet](https://www.espressif.com/sites/default/files/documentation/esp32_datasheet_en.pdf), [NXP PCF8574 datasheet](https://www.nxp.com.cn/docs/en/data-sheet/PCF8574_PCF8574A.pdf).

## Buttons and screen states

- **REFRESH/CHECK** (GPIO32, red) requests a frame during the player's turn or checks Stockfish's physical move when the LCD shows `CLICK TO CHECK`.
- **PLAY/STOP** (GPIO33) starts Play/baseline capture, stops an active camera search, and reviews a Vision move proposal. It does not run while a Stockfish move is waiting for Check.
- The LCD shows short English labels such as `YOUR TURN`, `WAITING CAMERA`, `WAIT STOCKFISH`, `CLICK TO CHECK`, `CHECKING BOARD`, `ARM MOVING`, and `GAME OVER`.

The standard character LCD font does not include Arabic glyphs. The LCD displays short English status labels and printable ASCII text, up to 32 characters across both rows.

## Connect from Chess Arm

Connect the Game Control ESP32 to the PC by USB. Select its COM port in Vision settings at 460800 baud. The main app and Arm Control use this same board; arm traffic is routed through GPIO25/26 to the arm ESP32, and camera traffic uses GPIO16/17 to the ESP32-CAM. Do not select a separate arm or camera COM port.

