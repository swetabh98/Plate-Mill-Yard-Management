@echo off
setlocal enabledelayedexpansion

REM =========================
REM Plateyard Alerts Daemon
REM Runs continuously and sends at 09:15 and 18:15
REM =========================

REM Go to project folder (update if needed)
cd /d "D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild"

REM Create logs folder if missing
if not exist "logs" mkdir "logs"

REM Build timestamp for log file name: YYYY-MM-DD_HH-MM-SS
for /f "tokens=1-3 delims=/- " %%a in ("%date%") do (
  set d1=%%a
  set d2=%%b
  set d3=%%c
)
for /f "tokens=1-3 delims=:." %%a in ("%time%") do (
  set t1=%%a
  set t2=%%b
  set t3=%%c
)

REM Some Windows locales give date as DD-MM-YYYY; some as MM/DD/YYYY.
REM We'll just use whatever comes and replace invalid chars.
set ts=%date%_%time%
set ts=%ts:/=-%
set ts=%ts::=-%
set ts=%ts: =%
set ts=%ts:.=-%

set LOGFILE=logs\alerts_daemon_%ts%.log

echo ================================================== >> "%LOGFILE%"
echo Starting Alerts Daemon at %date% %time% >> "%LOGFILE%"
echo Working Dir: %cd% >> "%LOGFILE%"
echo Log File: %LOGFILE% >> "%LOGFILE%"
echo ================================================== >> "%LOGFILE%"

REM OPTIONAL: set DB path explicitly (uncomment if you want to force it)
REM set YARD_DB_PATH=yard_logic\yard_data.db

REM OPTIONAL: override recipients (uncomment if needed)
REM set ALERT_EMAIL_TO=swetabh.sinha@jindalsteel.in
REM set ALERT_WHATSAPP_TO=9109951823

REM Start daemon (keeps running)
python alerts.py --daemon --times 09:15,18:15 >> "%LOGFILE%" 2>&1

REM If python exits unexpectedly, record it
echo ================================================== >> "%LOGFILE%"
echo Alerts Daemon STOPPED at %date% %time% >> "%LOGFILE%"
echo ================================================== >> "%LOGFILE%"

endlocal