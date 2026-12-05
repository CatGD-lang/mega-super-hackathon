@echo off
cd /d "%~dp0"
git status -s
git add -A
git commit -m "Update"
git push "https://github.com/WackFlow/hakaton-files" main
echo Gotovo!
pause
