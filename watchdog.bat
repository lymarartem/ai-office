@echo off
rem AI Office - watchdog. Double-click to run, works from any folder.
cd /d "%~dp0"
title AI Office - watchdog
".venv\Scripts\python.exe" -m office.watchdog
if errorlevel 1 (
  echo.
  echo Watchdog exited with an error. Window stays open so you can read it.
  pause
)
