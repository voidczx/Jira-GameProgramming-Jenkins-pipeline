@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "SCRIPT=%~dp0plugins\ra-task-pipeline\scripts\coord_dashboard.py"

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

rem If invoked with CLI arguments (e.g. --help / --no-open / --port), stay attached to console
if not "%~1"=="" (
    %PY_CMD% "%SCRIPT%" %*
    exit /b %errorlevel%
)

rem Double-clicked from Explorer: launch windowless via sibling pythonw.exe (no lingering black cmd window)
set "PYW_EXE="
for /f "usebackq delims=" %%I in (`%PY_CMD% -c "import pathlib, sys; p = pathlib.Path(sys.executable).with_name('pythonw.exe'); print(p if p.is_file() else '')"`) do set "PYW_EXE=%%I"
if defined PYW_EXE (
    start "" "%PYW_EXE%" "%SCRIPT%"
    exit /b 0
)

%PY_CMD% "%SCRIPT%"
if errorlevel 1 pause
exit /b %errorlevel%
