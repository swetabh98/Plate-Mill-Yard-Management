@echo off
setlocal EnableExtensions EnableDelayedExpansion

REM Change directory to specific path
cd /d "D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild"

REM ============================================================
REM Oracle -> SQLite auto-refresh (every 5 minutes)
REM Uses oracle_to_sqlite_preview.py --loop 300
REM ============================================================

REM --- Activate venv ---
if exist "venv\Scripts\activate.bat" (
  call "venv\Scripts\activate.bat"
) else (
  echo [ERROR] venv not found. Create it with: python -m venv venv
  pause
  exit /b 1
)

REM --- Oracle Thick Mode + Instant Client (FIXED PATH) ---
set "ORACLE_MODE=thick"
set "ORACLE_CLIENT_LIB=C:\oracle\instantclient_23_0"
set "PATH=%ORACLE_CLIENT_LIB%;%PATH%"

REM --- Oracle connection (edit these if needed) ---
set "ORACLE_USER=JSPLDB"
set "ORACLE_DSN=(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=172.19.1.34)(PORT=1521))(CONNECT_DATA=(SERVICE_NAME=MESDPROD)))"

REM --- Prompt password WITHOUT echo (PowerShell) ---
set "ORACLE_PASSWORD="
for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "$p=Read-Host 'Enter ORACLE_PASSWORD' -AsSecureString; $b=[Runtime.InteropServices.Marshal]::SecureStringToBSTR($p); $s=[Runtime.InteropServices.Marshal]::PtrToStringAuto($b); [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b); $s"`) do (
  set "ORACLE_PASSWORD=%%P"
)

if "%ORACLE_PASSWORD%"=="" (
  echo [ERROR] ORACLE_PASSWORD was empty. Aborting.
  pause
  exit /b 1
)

REM --- Output SQLite DB ---
set "SQLITE_DB=yard_data.db"

REM --- Defaults (override via args) ---
REM Usage:
REM   run_oracle_refresh_5min.bat
REM   run_oracle_refresh_5min.bat POP_PRODUCTION_T
REM   run_oracle_refresh_5min.bat POP_PRODUCTION_T MES
set "ORACLE_TABLE=POP_PRODUCTION_T"
set "ORACLE_SCHEMA="

if not "%~1"=="" set "ORACLE_TABLE=%~1"
if not "%~2"=="" set "ORACLE_SCHEMA=%~2"

REM --- Loop interval seconds (300 = 5 minutes) ---
set "LOOP_SECONDS=300"

echo.
echo ==============================
echo ORACLE_MODE=%ORACLE_MODE%
echo ORACLE_CLIENT_LIB=%ORACLE_CLIENT_LIB%
echo ORACLE_USER=%ORACLE_USER%
echo TABLE=%ORACLE_TABLE%
echo SCHEMA=%ORACLE_SCHEMA%
echo SQLITE_DB=%SQLITE_DB%
echo LOOP_SECONDS=%LOOP_SECONDS%
echo ==============================
echo.

REM --- Start 5-minute refresh loop ---
REM Notes:
REM - Script already filters EN_DATE for 2026
REM - Script dedups via __rowhash PRIMARY KEY + INSERT OR IGNORE
REM - CTRL+C to stop
python oracle_to_sqlite_preview.py "%ORACLE_TABLE%" ALL "%SQLITE_DB%" "%ORACLE_SCHEMA%" --loop %LOOP_SECONDS% --no-preview

echo.
pause
