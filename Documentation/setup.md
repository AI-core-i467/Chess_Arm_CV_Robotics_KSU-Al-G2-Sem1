# Windows installation

Chess Arm for Windows is a local Tkinter application; it does not need a browser or web server.

## First setup

From PowerShell in this folder:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Run `run.bat`. To see console output, use `run-debug.bat`. The project folder includes its Windows Stockfish executable.

## Local calibration

`config\arm.json` and `config\vision.json` contain the current local measurements, servo calibration, HOME pose, camera orientation, and board corners. Keep these files with this Windows copy when moving the project. The separate `Arm Control` utility keeps its own calibration in `Arm Control\arm_control.json`.

## USB connection

Connect the Game Control ESP32 to USB and select its COM port in Vision settings at 460800 baud. The camera and arm share that bridge; the arm ESP32 is connected to its UART. The Windows interface includes Play, Vision settings, the arm page, and the shared terminal.
