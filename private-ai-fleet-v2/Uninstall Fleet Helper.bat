@echo off
rem Removes Fleet Helper from this PC.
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
"%PY%" agent.py --uninstall-service
del /q agent_state.json 2>nul
echo Fleet Helper removed. This PC is no longer visible to the fleet.
timeout /t 3 >nul
exit /b 0
