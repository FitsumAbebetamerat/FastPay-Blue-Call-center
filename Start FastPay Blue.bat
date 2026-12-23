@echo off
set "D=Ubuntu-24.04"
if exist "%LOCALAPPDATA%\FastPayBlue\distro.txt" set /p D=<"%LOCALAPPDATA%\FastPayBlue\distro.txt"
rem FastPay Blue: start the contact center. Keep this window open; close it (or press Ctrl+C) to stop.
title FastPay Blue - running (close this window to stop)
echo.
echo  Starting FastPay Blue... the browser opens by itself when it is ready (about 1 minute).
echo  Keep this window open while you use FastPay Blue. Close it to stop everything.
echo.
start "" /b powershell.exe -NoProfile -WindowStyle Hidden -Command "for($i=0;$i -lt 120;$i++){try{Invoke-WebRequest http://localhost:8080/healthz -UseBasicParsing -TimeoutSec 2 | Out-Null; Start-Process 'http://localhost:8080'; break}catch{Start-Sleep 2}}"
wsl.exe -d %D% -u root -- fastpay-blue run
echo.
echo  FastPay Blue has stopped.
pause
