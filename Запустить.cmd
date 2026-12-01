@echo off
cd /d "%~dp0"
py -3 -B -m bonit %*
if errorlevel 1 pause
