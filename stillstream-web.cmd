@echo off
rem Double-click launcher for the built-in web console (Windows).
rem Starts the local server and opens the browser; closing this window stops it.
rem NOTE: keep this file ASCII-only. cmd.exe reads .cmd in the OEM codepage
rem (936 on Chinese Windows), so UTF-8 Chinese here breaks the parser.
setlocal
title stillstream console

rem Prefer the project's .venv, then the interpreter recorded at install time
rem (python may not be on PATH, or may point at a different environment).
rem Fall back to PATH if it is gone.
set "STILLSTREAM_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%STILLSTREAM_PY%" set "STILLSTREAM_PY=C:\Users\XuJiaHao\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if not exist "%STILLSTREAM_PY%" set "STILLSTREAM_PY="
if not defined STILLSTREAM_PY (
  where python >nul 2>nul && set "STILLSTREAM_PY=python"
)
if not defined STILLSTREAM_PY goto :nopython

"%STILLSTREAM_PY%" -m stillstream web --open
echo.
echo [stillstream] server stopped. Press any key to close.
pause >nul
exit /b 0

:nopython
echo [stillstream] No usable Python found.
echo.
echo Install Python, then run once in the project folder:
echo   python -m pip install -e .
pause
exit /b 1
