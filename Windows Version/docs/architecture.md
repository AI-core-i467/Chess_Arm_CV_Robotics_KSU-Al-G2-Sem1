# Architecture and game flow

## Main components

- `desktop_app.py` starts the Tkinter app in `ui/main_window.py`.
- `ui/` contains the Play, Vision, and Arm pages, plus shared widgets.
- `board_2d.py` renders and handles the clickable chessboard.
- `engine_uci.py` manages the local Stockfish process over UCI.
- `vision/vision_camera.py` and `arm_control.py` share one routed Game Control USB connection. Camera packets use the ESP32-CAM UART; tagged `ARM|` commands and replies use the arm UART. The host serial broker prevents the camera's binary transfer and arm command channel from consuming each other's bytes.
- `vision/board_geometry.py` orients the frame, maps the board, and translates image cells to chess squares.
- `vision/detector.py` extracts occupancy and move transitions from rectified images.
- `arm_control.py` plans arm poses and coordinates serial commands; `arm_protocol.py` contains protocol definitions.
- `Arm Control/arm_control_app.py` provides direct and calibration controls for the arm.
- The main app connects the arm channel at startup; its header connects or disconnects the camera and arm channels together. Stockfish arm execution is currently disabled, so black moves are played manually while direct arm controls remain available.
- `firmware/` contains the camera and arm Arduino sketches.
- `firmware/game_panel/` is the ESP32 USB bridge, LCD, and button controller. It shares the camera USB link with the desktop app.

## Vision to game

1. Connecting checks the bridge and camera but does not capture an image. **Play/Refresh** in the app or the red physical button requests exactly one frame; the camera does not continuously stream frames to the app.
2. The camera image is oriented according to the saved mirror, flip, and rotation settings. The board is rectified to an 8×8 grid using the saved board corners.
3. A baseline frame represents the last accepted physical position. When the user presses **Refresh**, a new frame is captured and compared with that baseline.
4. The detector proposes source/destination coordinates and displays them on the LCD. The user presses Play again to submit the proposal for chess legality review; legal moves are applied and illegal moves are rejected.
5. After a move is accepted, its frame is committed as the next baseline. The game board, move log, and Stockfish position then share the accepted move history.

The **Occupancy 8×8** widget appears on both Play and Vision. It maps the camera's 8×8 occupancy to chess orientation and compares it with the current game board: green borders indicate a match, red a difference, and amber an uncertain camera cell. The map reports occupancy and side (white/black); it does not identify individual piece types.

## Stockfish moves and Check

When **Ignore black changes; verify Stockfish's move** is enabled, a Stockfish move is applied to the 2D game board immediately. The app then waits for the user to press **Check**; it captures one frame for each press and does not poll the camera for this verification in the background. If the transition matches the expected move, that exact accepted frame is committed as the baseline for the next white move. An unclear or mismatching frame is not committed, and the user can correct the physical board and press **Check** again.

When arm automation is enabled, the arm performs the black move first, and the same visual check confirms the board after the motion. Without arm automation, the user makes the black move on the physical board before pressing **Check**.

## GitHub-ready data

Commit source, documentation, firmware, example configuration, and required board artwork. Keep `.venv/`, logs, local config files, downloaded engine binaries, and arm calibration files out of commits. The `.gitignore` contains the current exclusions. See [Install and run](setup.md) and [Project licensing status](../LICENSE).
