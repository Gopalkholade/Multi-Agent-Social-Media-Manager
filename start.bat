@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=%~dp0.venv\Scripts\python.exe"
if exist "%PYTHON%" goto launch
where python.exe >nul 2>nul
if errorlevel 1 (
    echo [start.bat] Python was not found. Install Python 3.12+ or create the project .venv.
    exit /b 1
)
set "PYTHON=python"

:launch
echo [start.bat] Starting Social Agent. Press Ctrl+C to stop.
"%PYTHON%" -m src.cli start %*
exit /b %ERRORLEVEL%
