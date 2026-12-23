@echo off
setlocal EnableExtensions

title Plate Mill Loading Point WhatsApp Scheduler

REM ============================================================
REM Plate Mill Loading Point WhatsApp Scheduler
REM ============================================================

set "APP_DIR=D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild"
set "SCRIPT=%APP_DIR%\loading_point_whatsapp_report.py"
set "LOGFILE=%APP_DIR%\loading_point_scheduler.log"

echo.
echo ============================================================
echo   PLATE MILL LOADING POINT WHATSAPP SCHEDULER
echo ============================================================
echo.

REM IMPORTANT:
REM Do not use parenthesized IF blocks here because APP_DIR contains
REM parentheses: "plateyard_ef_rebuild (2)".

if exist "%APP_DIR%\" goto APP_OK

echo ERROR: Application folder not found:
echo %APP_DIR%
echo.
pause
exit /b 1

:APP_OK
if exist "%SCRIPT%" goto SCRIPT_OK

echo ERROR: Python file not found:
echo %SCRIPT%
echo.
pause
exit /b 1

:SCRIPT_OK
cd /d "%APP_DIR%"
if errorlevel 1 goto CD_ERROR
goto FIND_PYTHON

:CD_ERROR
echo ERROR: Could not change directory to:
echo %APP_DIR%
echo.
pause
exit /b 1

:FIND_PYTHON
set "PYTHON_CMD="

where python.exe >nul 2>&1
if not errorlevel 1 set "PYTHON_CMD=python.exe"

if defined PYTHON_CMD goto PYTHON_OK

where py.exe >nul 2>&1
if not errorlevel 1 set "PYTHON_CMD=py.exe -3"

if defined PYTHON_CMD goto PYTHON_OK

echo ERROR: Python was not found in PATH.
echo.
echo Test these manually:
echo   python --version
echo   py --version
echo.
pause
exit /b 1

:PYTHON_OK
echo Application folder:
echo %APP_DIR%
echo.
echo Python command:
echo %PYTHON_CMD%
echo.
echo Python script:
echo %SCRIPT%
echo.
echo Automatic trigger times:
echo   05:35 AM
echo   01:35 PM
echo   09:35 PM
echo.
echo Log file:
echo %LOGFILE%
echo.
echo ============================================================
echo   SCHEDULER STARTING
echo   KEEP THIS WINDOW OPEN
echo ============================================================
echo.

:RUN
echo [%date% %time%] Starting Python scheduler...
echo [%date% %time%] Starting Python scheduler...>>"%LOGFILE%"

%PYTHON_CMD% "%SCRIPT%" --schedule >>"%LOGFILE%" 2>&1

set "RC=%ERRORLEVEL%"

echo.
echo [%date% %time%] Python scheduler stopped. Exit code: %RC%
echo [%date% %time%] Python scheduler stopped. Exit code: %RC%>>"%LOGFILE%"
echo.
echo Restarting in 10 seconds...
timeout /t 10 /nobreak >nul
goto RUN
