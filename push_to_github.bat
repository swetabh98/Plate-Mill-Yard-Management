@echo off
setlocal
cd /d "%~dp0"

where git >nul 2>&1
if errorlevel 1 set "PATH=C:\Program Files\Git\cmd;%PATH%"

echo Checking for changes...
git status --short

git status --porcelain | findstr . >nul
if errorlevel 1 (
    echo.
    echo No local file changes found. Checking if anything needs pushing...
    git push
    echo.
    pause
    exit /b 0
)

echo.
set "msg="
set /p "msg=Enter commit message (or press Enter for default): "
if not defined msg set "msg=Update %date% %time:~0,5%"
set "msg=%msg:"=%"

echo.
echo Staging changes...
git add .
if errorlevel 1 goto :fail

echo Committing: "%msg%"
git commit -m "%msg%"
if errorlevel 1 goto :fail

echo Pushing to GitHub...
git push
if errorlevel 1 goto :fail

echo.
echo Done! Your changes are now on GitHub.
pause
exit /b 0

:fail
echo.
echo Upload failed. Check the message above.
pause
exit /b 1
