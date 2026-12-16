@echo off
title FileSwipe
cd /d "%~dp0"
set PYTHONPATH=
where py >nul 2>nul && (py -3 server.py %* & goto :end)
where python >nul 2>nul && (python server.py %* & goto :end)
echo.
echo  FileSwipe needs Python 3.9 or newer.
echo  Get it from https://www.python.org/downloads/ (tick "Add python.exe to PATH"),
echo  or use FileSwipe.exe from the Releases page instead.
echo.
pause
:end
