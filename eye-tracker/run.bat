@echo off
cd /d "%~dp0"
if exist .venv\ready2 goto start

where py >nul 2>nul
if errorlevel 1 (
    echo Python is not installed. Get it from https://www.python.org/downloads/ then run this again.
    pause
    exit /b 1
)
echo Installing, this takes a few minutes...
if not exist .venv\Scripts\python.exe py -3 -m venv .venv
if errorlevel 1 goto failed
.venv\Scripts\python -m pip install -r requirements.txt
if errorlevel 1 goto failed
rem Optional second engine. Without it the tracker still works.
.venv\Scripts\python -m pip install --no-deps MNN==3.6.2 gazefollower==1.1.1
if errorlevel 1 goto start
echo ok> .venv\ready2

:start
.venv\Scripts\python eye_tracker.py %*
if errorlevel 1 goto failed
exit /b 0

:failed
echo.
echo Something went wrong, see the message above.
pause
exit /b 1
