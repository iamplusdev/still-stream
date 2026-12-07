@echo off
rem Compatibility alias: `xmd ...` (the pre-rename command) still works.
rem Remove this file once you no longer have scripts or notes using it.
call "%~dp0stillstream.cmd" %*
exit /b %ERRORLEVEL%
