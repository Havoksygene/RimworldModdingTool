@echo off
cd /d "%~dp0"
if exist .venv\ready goto start

where py >nul 2>nul
if errorlevel 1 (
    echo Python is not installed. Get it from https://www.python.org/downloads/ then run this again.
    pause
    exit /b 1
)
echo First start: installing, this takes a few minutes...
py -3 -m venv .venv
if errorlevel 1 goto failed
.venv\Scripts\python -m pip install -r requirements.txt
if errorlevel 1 goto failed
echo ok> .venv\ready

:start
.venv\Scripts\python eye_tracker.py %*
if errorlevel 1 goto failed
exit /b 0

:failed
echo.
echo Something went wrong, see the message above.
pause
exit /b 1
