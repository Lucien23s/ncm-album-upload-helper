@echo off
cd /d "%~dp0"

echo ==================================================
echo   NCM Album Upload Helper - Launcher
echo ==================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH. Please install Python 3.8+ first.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Creating Python virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

echo [2/3] Checking Python dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt -q
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies. Check your network/proxy and try again.
    pause
    exit /b 1
)

echo [3/3] Starting local server at http://127.0.0.1:8765 ...
echo       Browser will open automatically once ready. Close this window to stop.
echo.
set NCM_AUTO_OPEN=1
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8765
pause
