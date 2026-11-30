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
    echo [1/4] Creating Python virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

echo [2/4] Checking Python dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt -q
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies. Check your network/proxy and try again.
    pause
    exit /b 1
)

if not exist ".venv\.playwright_ready" (
    echo [3/4] Installing Playwright Chromium browser ^(first run only^)...
    ".venv\Scripts\python.exe" -m playwright install chromium
    if errorlevel 1 (
        echo [WARNING] Playwright Chromium install failed. Auto-fill may not work until installed.
    ) else (
        echo ok > ".venv\.playwright_ready"
    )
) else (
    echo [3/4] Playwright Chromium ready.
)

echo [4/4] Starting local server at http://127.0.0.1:8765 ...
echo       Close this window to stop the server.
echo.
start "" http://127.0.0.1:8765
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8765
pause
