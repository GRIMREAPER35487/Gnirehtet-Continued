@echo off
setlocal
title Gnirehtet Continued by Synthos
cd /d "%~dp0"

:: The native USB network link needs administrator rights (Windows Internet Connection Sharing).
:: Ask for them once here, unless already elevated or not needed (--no-elevate, ADB-only mode).
net session >nul 2>&1
if not errorlevel 1 goto :run
echo(%* | findstr /i /c:"--no-elevate" /c:"--elevated" /c:"--legacy" /c:"--adb-only" /c:"--mode adb" /c:"--mode=adb" >nul
if not errorlevel 1 goto :run

echo Requesting administrator rights for the native USB network link...
:: Pass the script path and arguments through environment variables, so that quotes in them are
:: never interpolated into the PowerShell command; [char]34 is a double quote.
set "GNIREHTET_LAUNCHER=%~f0"
set "GNIREHTET_ARGS=%*"
powershell -NoProfile -Command "$q = [char]34; try { Start-Process -FilePath $env:ComSpec -ArgumentList ('/c ' + $q + $q + $env:GNIREHTET_LAUNCHER + $q + ' --elevated ' + $env:GNIREHTET_ARGS + $q) -Verb RunAs -ErrorAction Stop; exit 0 } catch { exit 1 }"
if not errorlevel 1 exit /b 0
echo Administrator rights declined: starting without them (ADB reverse relay only).

:run
python gnirehtet_watchdog.py %*
if errorlevel 1 pause
endlocal
