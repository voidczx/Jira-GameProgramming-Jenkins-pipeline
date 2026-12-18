@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "SCRIPT=%~dp0install.py"

set "PY_CMD="
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
if not errorlevel 1 (
    set "PY_CMD=py -3"
) else (
    python -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY_CMD=python"
)

if not defined PY_CMD (
    echo [ERROR] Python 3.10+ not found in PATH. Please install Python 3.10+ first.
    pause
    exit /b 1
)

if "%~1"=="" (
    %PY_CMD% "%SCRIPT%" doctor --live
    set RC=%errorlevel%
    echo.
    pause
    exit /b %RC%
)

%PY_CMD% "%SCRIPT%" doctor %*
exit /b %errorlevel%
