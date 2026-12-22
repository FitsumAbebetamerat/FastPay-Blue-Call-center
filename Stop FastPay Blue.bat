@echo off
rem FastPay Blue: stop everything (if the running window was left open somewhere).
wsl.exe -d Ubuntu-24.04 -u root -- fastpay-blue stop
pause
