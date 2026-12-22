@echo off
rem FastPay Blue: double-click to install everything on this Windows PC (WSL, Ubuntu, FastPay Blue).
title FastPay Blue set-up
cd /d "%~dp0"
rem --- ask for administrator rights (once), then run again in the new window
net session >nul 2>&1
if errorlevel 1 (
  echo Asking for administrator rights - click Yes in the Windows prompt...
  powershell.exe -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs" 2>nul
  if errorlevel 1 (
    echo.
    echo Administrator rights were not given. Right-click "Install FastPay Blue.bat" and choose "Run as administrator".
    pause
  )
  exit /b
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0windows\setup.ps1"
echo.
echo Set-up window - you can read the messages above. A log is in %LOCALAPPDATA%\FastPayBlue\setup.log
pause
