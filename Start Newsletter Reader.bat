@echo off
REM Windows: double-click to start. The first start takes a minute to set up.
cd /d "%~dp0"
where py >nul 2>nul && (set PY=py -3) || (set PY=python)
if not exist ".venv\Scripts\python.exe" (
  echo First start: setting up, about a minute...
  %PY% -m venv .venv || (echo Python 3 is not installed. Get it from https://www.python.org/downloads/ & pause & exit /b 1)
)
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt || (echo Setup failed. & pause & exit /b 1)
".venv\Scripts\python.exe" -m nl web
pause
