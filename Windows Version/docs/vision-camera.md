# ESP32-CAM Vision through the ESP32 bridge

The desktop app connects to one Game Control ESP32 DevKit over USB. The DevKit drives the LCD and buttons while bridging image requests and JPEG data to the ESP32-CAM, and it shares that USB connection with the routed arm controller. Select the bridge COM port in Vision settings at 460800 baud.

Connecting to the bridge only checks that the ESP32 and camera are ready; it does not capture frames. Press **Play/Refresh** in the app or the red physical button to request one frame. The first Play capture establishes the board baseline; later presses each capture one frame to detect a move. When coordinates are detected, the app displays the proposal and waits for another Play press before checking it against the current legal chess moves. A legal proposal is applied; an illegal one is rejected and displayed. An unclear frame is reported and the app waits for the next button press instead of retrying in the background. When Stockfish move verification is enabled, the app waits for **Check** before requesting a frame to verify the black move. A confirmed frame becomes the baseline for the next move. If the arm moved the piece, wait for it to finish before pressing **Check**.

## UART wiring

| AI Thinker ESP32-CAM | ESP32 DevKit bridge |
| --- | --- |
| U0T / GPIO1 / TX | GPIO16 / RX2 |
| U0R / GPIO3 / RX | GPIO17 / TX2 |
| GND | GND |

Both boards use 3.3 V UART logic. Never connect 5 V to UART pins. Power the ESP32-CAM from its 5 V input using a stable supply. Disconnect these UART wires before flashing the camera, then reconnect them and connect the DevKit to the PC by USB.

## Upload the camera firmware

Use an external 3.3 V USB-UART adapter to flash the ESP32-CAM: adapter TX to GPIO3/RX, adapter RX to GPIO1/TX, and common GND. Pull GPIO0 to GND while resetting the camera into bootloader mode. Upload [`firmware/vision_camera/vision_camera.ino`](../firmware/vision_camera/vision_camera.ino) for the AI Thinker ESP32-CAM target, then disconnect GPIO0 from GND and restart. The camera firmware UART runs at 460800 baud and captures compressed VGA JPEG frames.

When the desktop opens the bridge USB port, it checks the bridge with `PING`/`EACK,1`, then sends exactly one `CAMERA?` readiness request. USB `PING` only confirms the bridge and does not start a hidden camera check. The bridge sends up to three camera UART PINGs over 2.5 seconds and replies `EACK,CAM,1` on a valid `EACK,1`, or one `EERR,CAMERA_NOT_READY` when the check expires. The app reports the failure and stays connected; it does not retry in a background loop. A later explicit frame request can make one new readiness check. After readiness, the bridge sends `CAPTURE`, stores the compressed JPEG temporarily, and checks its CRC32 before sending the complete `ECAM` packet to USB. The desktop checks the declared length and CRC32 again after USB transfer. The camera initializes at boot and waits for probes and capture commands; it does not stream frames continuously. It lets exposure and white balance stabilize on the first capture, then locks exposure and gain while keeping automatic white balance enabled.

For troubleshooting, check the Vision log for bridge stages: `CAMERA_PROBE_ATTEMPT|1/1` marks the app's single readiness request; `CAMERA_PROBE_TIMEOUT` or `CAMERA_PROBE_REJECTED` records its result; the `CAMERA_NOT_READY` detail includes UART receive bytes and the last byte; `CAMERA_PING_SENT` marks a bridge-to-camera probe; `CAMERA_READY` confirms the camera replied; `CAPTURE_SENT` means the frame request went to it; `CAMERA_HEADER_OK` means the camera began a valid packet; `JPEG_RX_DONE` means all declared bytes reached the bridge; `CRC_OK` means the camera-to-bridge payload passed; and `USB_SEND_DONE` means the bridge sent the frame. `CRC_FAIL_RETRY` means the bridge discarded a bad copy and is trying again. If the one check fails, check the UART pair, common ground, stable camera power, baud rate, and both firmware uploads. The LCD also shows the current stage or a short error label.

## Standalone preview

Run `.venv\Scripts\python.exe -m vision.vision_camera` on Windows or `.venv/bin/python -m vision.vision_camera` on Linux. Choose the bridge port with `--port COMx` or a path such as `/dev/ttyUSB0`. USB and camera UART both use 460800 baud.

## Move detection

The app uses manually selected board corners to rectify the board. It stores an occupancy baseline and compares changed squares on later frames. It accepts a detected move only when the source/destination changes agree with a legal chess move. Unclear frames and illegal transitions leave the previous baseline intact. The 8×8 occupancy map shows occupied white/black squares, but does not identify piece types.
