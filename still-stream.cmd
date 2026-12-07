@echo off
rem Alias so that `still-stream ...` also works inside this directory.
call "%~dp0stillstream.cmd" %*
exit /b %ERRORLEVEL%
