# Запуск бота из локального .venv без активации окружения.
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Host "Не найден .venv. Создай окружение: python -m venv .venv" -ForegroundColor Red
    exit 1
}

& $python (Join-Path $PSScriptRoot "main.py") @args
exit $LASTEXITCODE
