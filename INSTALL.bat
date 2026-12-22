@echo off
title Zoom ^& Teams Transcriber - Installer

echo ============================================================
echo   Zoom ^& Teams Meeting Transcriber - One-Click Installer
echo ============================================================
echo.

:: ── Step 1: Check Python ──────────────────────────────────────────────────────
echo [1/3] Checking Python...
python --version >nul 2>&1
if errorlevel 1 (
    echo.
    echo  Python is not installed.
    echo  Please install Python 3.10+ from https://python.org
    echo  Make sure to tick "Add Python to PATH" during install.
    echo.
    pause
    exit /b 1
)
python --version
echo  OK

:: ── Step 2: Install Python packages ──────────────────────────────────────────
echo.
echo [2/3] Installing Python packages (this may take a few minutes)...
pip install -r "%~dp0requirements.txt" --user --quiet
if errorlevel 1 (
    echo  ERROR: Package installation failed. Check your internet connection.
    pause
    exit /b 1
)
echo  OK

:: ── Step 3: Create desktop shortcut ──────────────────────────────────────────
echo.
echo [3/3] Creating desktop shortcut...
python "%~dp0create_icon.py"
echo  OK

echo.
echo ============================================================
echo   Installation complete!
echo.
echo   The app will appear on your Desktop.
echo   Double-click to launch - it runs silently in the system tray.
echo   Check your setup any time with:  python zoom_transcriber.py --selftest
echo.
echo   Transcripts saved to: %USERPROFILE%\Documents\ZoomTranscripts
echo ============================================================
echo.
pause
