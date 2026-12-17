@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Python environment not found.
    echo Open PowerShell in this folder and run:
    echo py -m venv .venv
    echo .venv\Scripts\python.exe -m pip install -r requirements.txt
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -X faulthandler -u "desktop_app.py"
echo.
echo Chess Arm exited with code %ERRORLEVEL%.
pause
endlocal
