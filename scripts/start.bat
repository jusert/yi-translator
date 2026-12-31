@echo off
cd /d "%~dp0.."
if exist "YiLauncher.exe" (
  start "" "YiLauncher.exe"
  exit /b 0
)
if not exist ".venv\Scripts\python.exe" (
  echo Development environment missing. Install requirements-desktop.txt first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" yi/main.py desktop
