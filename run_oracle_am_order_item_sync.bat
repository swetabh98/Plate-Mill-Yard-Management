@echo off
setlocal EnableExtensions EnableDelayedExpansion

REM Change directory to specific path
cd /d "D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild"

REM ============================================================
REM AM_ORDER_ITEM_T -> SQLite sync (today+yesterday + 5-min loop)
REM ============================================================

if exist "venv\Scripts\activate.bat" (
  call "venv\Scripts\activate.bat"
) else (
  echo [ERROR] venv not found. Create it with: python -m venv venv
  pause
  exit /b 1
)

REM --- Oracle Thick Mode + Instant Client ---
set "ORACLE_MODE=thick"
set "ORACLE_CLIENT_LIB=C:\oracle\instantclient_23_0"
set "PATH=%ORACLE_CLIENT_LIB%;%PATH%"

set "ORACLE_USER=JSPLDB"
set "ORACLE_DSN=(DESCRIPTION=(ADDRESS=(PROTOCOL=TCP)(HOST=172.19.1.34)(PORT=1521))(CONNECT_DATA=(SERVICE_NAME=MESDPROD)))"

set "ORACLE_PASSWORD="
for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "$p=Read-Host 'Enter ORACLE_PASSWORD' -AsSecureString; $b=[Runtime.InteropServices.Marshal]::SecureStringToBSTR($p); $s=[Runtime.InteropServices.Marshal]::PtrToStringAuto($b); [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b); $s"`) do (
  set "ORACLE_PASSWORD=%%P"
)

if "%ORACLE_PASSWORD%"=="" (
  echo [ERROR] ORACLE_PASSWORD was empty. Aborting.
  pause
  exit /b 1
)

set "SQLITE_DB=yard_data.db"
set "ORACLE_TABLE=AM_ORDER_ITEM_T"
set "ORACLE_SCHEMA="

if not "%~1"=="" set "ORACLE_TABLE=%~1"
if not "%~2"=="" set "ORACLE_SCHEMA=%~2"

echo.
echo ==============================
echo ORACLE_MODE=%ORACLE_MODE%
echo ORACLE_CLIENT_LIB=%ORACLE_CLIENT_LIB%
echo ORACLE_USER=%ORACLE_USER%
echo TABLE=%ORACLE_TABLE%
echo SCHEMA=%ORACLE_SCHEMA%
echo SQLITE_DB=%SQLITE_DB%
echo ==============================
echo.

REM Use named arguments so blank schema does not become an extra positional argument.
if "%ORACLE_SCHEMA%"=="" (
  python oracle_to_sqlite_am_order_item_t.py --source-table "%ORACLE_TABLE%" --sqlite-db "%SQLITE_DB%" --dest-table "oracle_AM_ORDER_ITEM_T" --date-col EFFECT_FROM_DT --loop 300 --no-preview
) else (
  python oracle_to_sqlite_am_order_item_t.py --schema "%ORACLE_SCHEMA%" --source-table "%ORACLE_TABLE%" --sqlite-db "%SQLITE_DB%" --dest-table "oracle_AM_ORDER_ITEM_T" --date-col EFFECT_FROM_DT --loop 300 --no-preview
)

echo.
pause