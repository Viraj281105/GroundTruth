@echo off
rem One touch: double-click to build and start the whole GroundTruth stack in Docker.
rem Pass down, status, logs or reset to manage it (see scripts\gtfinal.ps1).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\gtfinal.ps1" %*
if errorlevel 1 pause
