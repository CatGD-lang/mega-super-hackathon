@echo off
cd /d "%~dp0"
git status -s
git add -A
git commit -m "Update"
git push --force origin main
echo Gotovo. Faily otpravleny.
pause
