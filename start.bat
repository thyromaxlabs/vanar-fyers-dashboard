@echo off
cd /d "%~dp0"
title Vanar Order Dashboard - keep this window open
set PY=python
if exist ".venv\Scripts\python.exe" set PY=.venv\Scripts\python.exe
start "" /b cmd /c "timeout /t 3 /nobreak >nul && start http://127.0.0.1:8765"
%PY% app.py
pause
