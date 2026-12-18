@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "SCRIPT=%~dp0install.py"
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

if "%~1"=="" (
    "%PY_EXE%" "%SCRIPT%" doctor --live
    set RC=%errorlevel%
    echo.
    pause
    exit /b %RC%
)

"%PY_EXE%" "%SCRIPT%" doctor %*
exit /b %errorlevel%
