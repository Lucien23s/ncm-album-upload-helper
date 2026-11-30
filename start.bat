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

rem Reuse local .venv if present; otherwise use one shared venv in %LOCALAPPDATA%
rem so re-downloading new ZIP versions never creates duplicate ~150MB venvs.
set "VENV_DIR=%LOCALAPPDATA%\ncm-album-helper\venv"
if exist ".venv\Scripts\python.exe" (
    set "VENV_DIR=%CD%\.venv"
)

if not exist "%VENV_DIR%\Scripts\python.exe" (
    echo [1/3] Creating shared Python virtual environment at:
    echo       %VENV_DIR%
    python -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
) else (
    echo [1/3] Reusing Python virtual environment: %VENV_DIR%
)

set "REQ_STAMP=%VENV_DIR%\.req_installed"
fc /b "requirements.txt" "%REQ_STAMP%" >nul 2>nul
if errorlevel 1 (
    echo [2/3] Installing / updating Python dependencies...
    "%VENV_DIR%\Scripts\python.exe" -m pip install -r requirements.txt -q
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies. Check your network/proxy and try again.
        pause
        exit /b 1
    )
    copy /y "requirements.txt" "%REQ_STAMP%" >nul
) else (
    echo [2/3] Python dependencies already up to date.
)

echo [3/3] Starting local server at http://127.0.0.1:8765 ...
echo       Browser will open automatically once ready. Close this window to stop.
echo.
set NCM_AUTO_OPEN=1
"%VENV_DIR%\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8765
pause
