@echo off
setlocal
set "ROOT=%~dp0"
set PYTHONUTF8=1
set PYTHONDONTWRITEBYTECODE=1
if not exist "%ROOT%venv\Scripts\python.exe" exit /b 2
"%ROOT%venv\Scripts\python.exe" -B "%ROOT%edap_archive_diagnostics.py" %*
exit /b %errorlevel%
