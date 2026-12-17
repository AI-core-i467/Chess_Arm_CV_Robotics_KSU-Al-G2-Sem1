# Troubleshooting

## App does not start

- Start it from the repository root using `run-debug.bat` on Windows to see the console error.
- Confirm dependencies were installed into the same `.venv` used by the launcher.
- On Raspberry Pi OS, use a graphical desktop session and install the OS Tkinter package (`python3-tk`).
- Check `logs/chess-arm-crash.log` for the recorded traceback.

## Camera does not connect

- Select the bridge COM port and 460800 baud in Vision settings. Upload the current `game_panel.ino` to the DevKit and `vision_camera.ino` to the AI Thinker ESP32-CAM; both are required for the readiness probe.
- On connect, the Vision status should first show `بفحص اتصال USB مع ESP32...`, then `ESP32 متصل عبر USB؛ بفحص الكاميرا الآن...`, then `ESP32 متصل؛ الكاميرا جاهزة`. This confirms the app checks the two links separately.
- If the log says the bridge did not answer `PING`, check the USB COM port, 460800 baud, and bridge firmware.
- If the bridge answers `PING` but `CAMERA_READY` never appears, check ESP-CAM power, crossed GPIO1/GPIO3 UART wires, shared GND, and camera firmware. After flashing, disconnect the USB-UART adapter from the camera, especially its TX wire to GPIO3, before connecting the bridge TX there.
- The `CAMERA_NOT_READY` diagnostic includes `rx=` and `last=`. `rx=0` means the bridge received no camera UART bytes; check camera TX/GPIO1 to bridge RX/GPIO16, common GND, and camera power. If `rx` is nonzero but no valid `EACK,1` arrived, check both baud settings (460800), crossed TX/RX, and disconnect any other UART transmitter from GPIO3.
- `CAMERA_HEADER_OK` means UART commands and the camera response are working. `JPEG_RX_DONE` means the whole JPEG reached the bridge; `CRC_OK` means it passed the camera-to-bridge checksum.
- `CAMERA_CRC_MISMATCH` after the retry means UART bytes arrived corrupted; shorten the UART wires, keep 460800 baud, and use stable power.
- `JPEG_TOO_LARGE` means the JPEG exceeded the bridge's 128 KiB buffer limit. Lower the camera resolution or increase the JPEG compression setting (`jpeg_quality`) to shrink frames. Increase the bridge buffer only if it has enough free heap.
- `EERR,CAMERA_INIT` means UART communication works, but the camera failed to initialize; recheck the selected ESP32-CAM board and camera ribbon.
- Close Arduino Serial Monitor or any other process using that port.
- Confirm the UART uses 3.3 V signal levels and that TX/RX are crossed with a shared ground. See [Vision camera](vision-camera.md).
- Confirm the ESP32-CAM firmware is installed and that the chosen board is AI Thinker ESP32-CAM.

## Board detection or Occupancy map looks wrong

- Select all four board corners again and make sure they follow the corner order requested in the selector.
- Set `a1` corner, file direction, mirror, flip, and rotation to match the camera view.
- Keep the camera fixed and the whole board in frame; remove hands from the board before capturing.
- Compare the observed side markers and the game's expected position in the Occupancy map. Amber cells are uncertain; red borders identify known differences.
- If the game state no longer matches the physical board, correct the position and use the available resync/baseline flow before searching for another move.

## Check does not accept the physical move

- Confirm the 2D board shows the expected Stockfish move.
- Make the same move on the physical board, then press **Check**. Each press captures one frame.
- Wait for the arm to finish before pressing **Check** when using arm automation.
- If the frame is unclear, correct lighting or framing and press **Check** again. An unaccepted frame is not made the next baseline.

## Stockfish is unavailable

- Download a platform-compatible build using the guide in [Stockfish](stockfish.md).
- Keep the executable and `Copying.txt` license notice in the engine folder.
- A Windows binary is not compatible with Raspberry Pi OS/Linux ARM64.

## Arm does not connect or move

- Close Serial Monitor, verify the selected port, and confirm the firmware reports `READY fw=11 axes=6 pca=1 enabled=0`.
- Check the PCA9685 wiring, shared ground, and separate servo supply described in [Arm control](arm-control.md).
- Keep the arm disarmed while confirming channel direction and limits. Use the power cutoff and keep the motion path clear.
- Firmware completion is based on commanded motion; the arm does not have joint-position or piece-grip sensors.
