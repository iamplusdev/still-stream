@echo off
rem Stillstream launcher for cmd.exe
rem Prefer the project's .venv (pip install -e . installs the package there),
rem then the interpreter recorded at install time, so it works even when its
rem Scripts directory is not on PATH.
setlocal
set "STILLSTREAM_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%STILLSTREAM_PY%" set "STILLSTREAM_PY=C:\Users\XuJiaHao\.workbuddy\binaries\python\versions\3.13.12\python.exe"

if not exist "%STILLSTREAM_PY%" goto :nopython

"%STILLSTREAM_PY%" -m stillstream %*
exit /b %ERRORLEVEL%

:nopython
echo [stillstream] Python interpreter not found:
echo       %STILLSTREAM_PY%
echo.
echo Rebuild the environment with:
echo   python -m pip install -e .
exit /b 1
