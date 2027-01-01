@echo off
setlocal

set "KIOSK_PORT=8001"
set "PROJECT_DIR=%~dp0"
cd /d "%PROJECT_DIR%"

where py >nul 2>&1
if not errorlevel 1 (
    set "PYTHON_CMD=py -3.13"
) else (
    set "PYTHON_CMD=python"
)

%PYTHON_CMD% -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo Unable to install dependencies.
    pause
    exit /b 1
)

start "Self Xerox Kiosk" /D "%PROJECT_DIR%" %PYTHON_CMD% app.py

for /l %%i in (1,1,20) do (
    curl -fsS http://127.0.0.1:8001/ >nul 2>&1
    if not errorlevel 1 goto ready
    timeout /t 1 /nobreak >nul
)

echo.
echo Kiosk server did not start on port 8001.
pause
exit /b 1

:ready
start "" http://127.0.0.1:8001/
start "" http://127.0.0.1:8001/admin
exit