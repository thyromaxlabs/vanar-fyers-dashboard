@echo off
cd /d "%~dp0"
echo Installing the Fyers library (one time only)...
python -m pip install --upgrade fyers-apiv3
echo.
echo Done. Now double-click start.bat
pause
