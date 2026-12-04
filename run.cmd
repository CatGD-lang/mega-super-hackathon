@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo venv not found. Create it with: python -m venv .venv
    exit /b 1
)
".venv\Scripts\python.exe" main.py %*
exit /b %ERRORLEVEL%
