@echo off
cd /d "%~dp0"
git fetch "https://github.com" main
git reset --hard FETCH_HEAD
echo Gotovo! Aktualnye faily:
dir /b
pause
