@echo off
rem Double-click once. Fleet Helper then starts at every logon, makes this PC visible to the
rem fleet admin, and asks you (with a popup) before it ever joins.
cd /d "%~dp0"
set "PY="
for %%V in (314 313 312 311 310) do (
  if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
  if not defined PY if exist "%ProgramFiles%\Python%%V\python.exe" set "PY=%ProgramFiles%\Python%%V\python.exe"
)
if not defined PY (
  where py >nul 2>nul && set "PY=py"
)
if not defined PY (
  echo Python 3 was not found. Install it from python.org, ticking "Add python.exe to PATH",
  echo then double-click this file again.
  pause
  exit /b 1
)
"%PY%" agent.py --install-service
if errorlevel 1 (
  echo Something went wrong: see the message above.
  pause
  exit /b 1
)
exit /b 0
