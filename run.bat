@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=python"
where python >nul 2>nul
if errorlevel 1 set "PYTHON=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"

if not exist ".venv\Scripts\python.exe" (
  echo [AURUM] Creating virtual environment...
  "%PYTHON%" -m venv .venv
  if errorlevel 1 exit /b 1
)

echo [AURUM] Checking dependencies...
".venv\Scripts\python.exe" -m pip install --quiet "pip>=26.2"
if errorlevel 1 exit /b 1
".venv\Scripts\python.exe" -m pip install -r requirements.txt --quiet
if errorlevel 1 exit /b 1

".venv\Scripts\python.exe" -m app.auth --if-missing
if errorlevel 1 exit /b 1

".venv\Scripts\python.exe" -c "from app import config; print(config.PORT)" > "%TEMP%\aurum_port.txt"
set /p PORT=<"%TEMP%\aurum_port.txt"
del "%TEMP%\aurum_port.txt" >nul 2>nul
if not defined PORT set "PORT=8000"

echo.
echo  AURUM is starting at http://127.0.0.1:%PORT%
echo  Paper execution is enabled. Delta India live orders require setup and manual confirmation.
echo  Press Ctrl+C to stop.
echo.

start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 6; Start-Process 'http://127.0.0.1:%PORT%'"
".venv\Scripts\python.exe" -m app
