@echo off
setlocal
for %%I in ("%~dp0..") do set "PROJECT_DIR=%%~fI"
set "APP_DIR=%~dp0"
pushd "%APP_DIR%"

if not exist "%PROJECT_DIR%\.venv\Scripts\python.exe" (
    echo Project Python environment not found.
    echo Create it from the project folder with:
    echo py -m venv .venv
    echo .venv\Scripts\python.exe -m pip install -r requirements.txt
    pause
    exit /b 1
)

title Actim arm - ESP32 Firmware v11
echo Launching Actim arm from:
echo %APP_DIR%
"%PROJECT_DIR%\.venv\Scripts\python.exe" -X faulthandler -u "%APP_DIR%arm_control_app.py"
set "APP_EXIT=%ERRORLEVEL%"
if not "%APP_EXIT%"=="0" (
    echo.
    echo Actim arm closed with an error.
    pause
)

popd
endlocal

