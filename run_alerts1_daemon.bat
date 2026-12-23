@echo off
setlocal enabledelayedexpansion

REM =========================
REM Plateyard Alerts1 Daemon
REM Runs continuously and sends at 06:00, 14:00 and 22:00
REM =========================

REM Go to project folder
cd /d "D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild"

REM Create logs folder if missing
if not exist "logs" mkdir "logs"

REM Build timestamp for log file name
set ts=%date%_%time%
set ts=%ts:/=-%
set ts=%ts::=-%
set ts=%ts: =%
set ts=%ts:.=-%

set LOGFILE=logs\alerts1_daemon_%ts%.log

echo ==================================================
echo Starting Alerts1 Daemon at %date% %time%
echo Working Dir: %cd%
echo Log File: %LOGFILE%
echo ==================================================

echo ================================================== >> "%LOGFILE%"
echo Starting Alerts1 Daemon at %date% %time% >> "%LOGFILE%"
echo Working Dir: %cd% >> "%LOGFILE%"
echo Log File: %LOGFILE% >> "%LOGFILE%"
echo ================================================== >> "%LOGFILE%"

REM Start daemon
REM Shows output live on screen AND saves it in the log file
python alerts1.py --daemon --times 06:00,14:00,22:00 2>&1 | powershell -Command "Tee-Object -FilePath '%LOGFILE%' -Append"

REM If python exits unexpectedly, record it
echo ==================================================
echo Alerts1 Daemon STOPPED at %date% %time%
echo ==================================================

echo ================================================== >> "%LOGFILE%"
echo Alerts1 Daemon STOPPED at %date% %time% >> "%LOGFILE%"
echo ================================================== >> "%LOGFILE%"

endlocal
pause