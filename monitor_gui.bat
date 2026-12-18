@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "SCRIPT=%~dp0plugins\ra-task-pipeline\scripts\coord_dashboard.py"
set "ENSURE_PS=%~dp0scripts\ensure_python.ps1"

set "PY_ORIGIN="
set "PY_EXE="
for /f "usebackq tokens=1,* delims=;" %%A in (`powershell -NoProfile -ExecutionPolicy Bypass -File "%ENSURE_PS%"`) do (
    set "PY_ORIGIN=%%A"
    set "PY_EXE=%%B"
)

if not defined PY_EXE (
    echo.
    echo [ERROR] 无法准备 Python 3.10+ 运行环境。
    pause
    exit /b 1
)
if not exist "%PY_EXE%" (
    echo [ERROR] Python executable not found: "%PY_EXE%"
    pause
    exit /b 1
)

if /i "%PY_ORIGIN%"=="ISOLATED" set "RA_ISOLATED_PYTHON=1"

rem If invoked with CLI arguments (e.g. --help / --no-open / --port), stay attached to console
if not "%~1"=="" (
    "%PY_EXE%" "%SCRIPT%" %*
    exit /b %errorlevel%
)

rem Double-clicked from Explorer: launch windowless via sibling pythonw.exe (no lingering black cmd window)
for %%I in ("%PY_EXE%") do set "PYW_EXE=%%~dpIpythonw.exe"
if exist "%PYW_EXE%" (
    start "" "%PYW_EXE%" "%SCRIPT%"
    exit /b 0
)

"%PY_EXE%" "%SCRIPT%"
if errorlevel 1 pause
exit /b %errorlevel%
