@echo off
cd /d "%~dp0"
git fetch "https://github.com/WackFlow/hakaton-files" main
git reset --hard FETCH_HEAD
echo Gotovo! Aktualnye faily:
dir /b
pause
