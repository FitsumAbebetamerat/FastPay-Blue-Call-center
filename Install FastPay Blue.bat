@echo off
rem FastPay Blue: double-click to install everything on this Windows PC (WSL, Ubuntu, FastPay Blue).
title FastPay Blue set-up
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0windows\setup.ps1"
