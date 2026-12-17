# Firmware

كل ملفات Arduino موجودة هنا، وكل sketch في مجلد يحمل الاسم نفسه لتسهيل فتحه ورفعه من Arduino IDE.

## Arm controller

- Sketch: [`arm_controller/arm_controller.ino`](arm_controller/arm_controller.ino)
- Firmware protocol: version 11, six servo axes, PCA9685; direct USB UART0 is 115200 baud.
- Control can arrive on USB UART0 for legacy direct control or UART1 on GPIO16 RX / GPIO17 TX at 115200 baud. In the Game Control setup, use UART1; its USB bridge is the PC's only COM connection.
- Arm Control waits for `READY fw=11 axes=6 pca=1 enabled=0` before controlling the board.
- Electrical and calibration notes: [Arm control](arm-control.md).

## Vision camera

- Sketch: [`vision_camera/vision_camera.ino`](vision_camera/vision_camera.ino)
- Board: AI Thinker ESP32-CAM.
- UART to the bridge: 460800 baud, 3.3 V logic. Protocol v1 accepts `CAPTURE` and returns a length/CRC checked JPEG packet. The desktop connects to the bridge, which proxies capture requests and image bytes.
- Wiring and upload steps: [Vision camera](vision-camera.md).

## Game panel

- Sketch: [`../firmware/game_panel/game_panel.ino`](../firmware/game_panel/game_panel.ino)
- Board: ESP32 Dev Module bridging the ESP32-CAM UART, with a 16×2 I2C character LCD and two push buttons.
- USB serial: 460800 baud; local `PING` handshake, `D|line1|line2` display updates, camera packets, `BUTTON|...` events, and `ARM|...` command/reply tunnel.
- Arm UART: GPIO25 TX / GPIO26 RX at 115200 baud, connected to arm ESP32 GPIO16 RX / GPIO17 TX.
- Wiring, status labels, and serial messages: [ESP32 game panel](game-panel.md).
