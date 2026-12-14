@echo off
setlocal
cd /d "%~dp0"

rem Сайт запускается вторым процессом: сначала бот (run.cmd), он же применяет
rem миграции. Без готовой базы API отвечает 503 «база данных не найдена».
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%~dp0..\bot\.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo venv not found. Create it with: python -m venv .venv
    echo then: .venv\Scripts\python.exe -m pip install -r requirements.txt
    exit /b 1
)

"%PY%" -m uvicorn web.app:app --host 127.0.0.1 --port 8090 %*
exit /b %ERRORLEVEL%
