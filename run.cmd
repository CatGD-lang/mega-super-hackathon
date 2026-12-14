@echo off
setlocal
cd /d "%~dp0"

rem Бот применяет миграции SQLite и должен работать одновременно с сайтом.
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%~dp0..\bot\.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo venv not found. Create it with: python -m venv .venv
    echo then: .venv\Scripts\python.exe -m pip install -r requirements.txt
    exit /b 1
)

"%PY%" main.py %*
exit /b %ERRORLEVEL%
