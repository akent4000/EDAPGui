@echo off
cd /d "%~dp0"
set PYTHONFAULTHANDLER=1
"%~dp0venv\Scripts\python.exe" -B "%~dp0EDAPGui.py"
if errorlevel 1 pause
