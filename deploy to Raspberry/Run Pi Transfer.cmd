@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Deploy to Raspberry Pi.ps1"
echo.
pause
