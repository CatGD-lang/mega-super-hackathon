@echo off
cd /d "%~dp0"
git fetch origin main
git reset --hard FETCH_HEAD
git clean -fd
echo Gotovo. Aktualnye faily:
dir /b
pause
