@echo off
setlocal
cd /d "%~dp0"

echo Telegram Account Manager - diagnostic launcher
echo Recommended normal launch: START.vbs (without console)
echo.

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" launcher.pyw
    exit /b %ERRORLEVEL%
)

py -3.11 launcher.pyw
if not errorlevel 1 exit /b 0
py -3 launcher.pyw
if not errorlevel 1 exit /b 0
python launcher.pyw
if not errorlevel 1 exit /b 0

echo.
echo Python 3 was not found. Install Python 3.11+ and try again.
pause
exit /b 1
