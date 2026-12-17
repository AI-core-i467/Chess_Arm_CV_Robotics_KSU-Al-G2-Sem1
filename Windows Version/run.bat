@echo off
setlocal
set "PROJECT_DIR=%~dp0"
pushd "%PROJECT_DIR%"
title Chess Arm Launcher
echo Launching Chess Arm from:
echo %PROJECT_DIR%

if not exist "%PROJECT_DIR%.venv\Scripts\python.exe" (
    echo Python environment not found.
    echo Open PowerShell in this folder and run:
    echo py -m venv .venv
    echo .venv\Scripts\python.exe -m pip install -r requirements.txt
    pause
    exit /b 1
)

if not exist "%PROJECT_DIR%logs" mkdir "%PROJECT_DIR%logs"
"%PROJECT_DIR%.venv\Scripts\python.exe" -X faulthandler -u "%PROJECT_DIR%desktop_app.py" >"%PROJECT_DIR%logs\chess-arm-crash.log" 2>&1
set "APP_EXIT=%ERRORLEVEL%"
if not "%APP_EXIT%"=="0" (
    echo.
    echo Chess Arm closed with an error. Diagnostic log: logs\chess-arm-crash.log
    type "%PROJECT_DIR%logs\chess-arm-crash.log"
    pause
)
popd
endlocal
