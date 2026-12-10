@echo off
rem Double-click to make this PC available to the private AI fleet. Keep this window open.
rem The admin sees this PC on the dashboard and invites it; you get a popup to Allow.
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
"%PY%" agent.py
pause
