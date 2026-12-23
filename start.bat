@echo off
title Clip Cutter
cd /d "%~dp0"
if not exist "%~dp0launch.ps1" (
  echo Please unzip the whole folder first: right-click the zip and choose Extract All.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch.ps1"
pause
