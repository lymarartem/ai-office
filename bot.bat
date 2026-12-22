@echo off
rem AI Office - bot. Double-click to run, works from any folder.
cd /d "%~dp0"
title AI Office - bot
".venv\Scripts\python.exe" -m office
if errorlevel 1 (
  echo.
  echo Bot exited with an error. Window stays open so you can read it.
  pause
)
