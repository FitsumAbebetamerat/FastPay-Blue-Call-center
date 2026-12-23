@echo off
set "D=Ubuntu-24.04"
if exist "%LOCALAPPDATA%\FastPayBlue\distro.txt" set /p D=<"%LOCALAPPDATA%\FastPayBlue\distro.txt"
rem FastPay Blue: stop everything (if the running window was left open somewhere).
wsl.exe -d %D% -u root -- fastpay-blue stop
pause
