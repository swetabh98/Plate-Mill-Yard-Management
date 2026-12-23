@echo off
setlocal EnableExtensions DisableDelayedExpansion
title BEST-KEY MERGE DEBUG RUNNER

echo ==================================================
echo [INFO] BAT started OK
echo [INFO] Script: %~f0
echo [INFO] Current dir: %CD%
echo ==================================================
echo.

set "PROJ=D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild"

REM ---- Make a log file in TEMP ----
set "LOG=%TEMP%\merge_bestkey_runner.log"
echo ===== START ===== > "%LOG%"
echo [INFO] PROJ=%PROJ%>>"%LOG%"
echo [INFO] Started from: %CD%>>"%LOG%"

REM ---- Move to project folder ----
pushd "%PROJ%" 1>>"%LOG%" 2>>&1
if errorlevel 1 (
  echo [ERROR] pushd failed to: "%PROJ%"
  echo [ERROR] pushd failed>>"%LOG%"
  echo [INFO] Log: "%LOG%"
  pause
  exit /b 1
)

echo [INFO] Now in: %CD%
echo [INFO] Now in: %CD%>>"%LOG%"

REM ---- Use venv python directly ----
set "VENV_PY=%CD%\venv\Scripts\python.exe"
if not exist "%VENV_PY%" (
  echo [ERROR] Missing venv python: "%VENV_PY%"
  echo [ERROR] Missing venv python>>"%LOG%"
  echo [HINT] Create it: python -m venv venv
  echo [INFO] Log: "%LOG%"
  popd
  pause
  exit /b 1
)

echo [INFO] Using: %VENV_PY%
echo [INFO] Using: %VENV_PY%>>"%LOG%"

"%VENV_PY%" --version >>"%LOG%" 2>>&1
"%VENV_PY%" -c "import sys; print(sys.executable)" >>"%LOG%" 2>>&1

REM ---- Script check ----
set "PY_SCRIPT=%CD%\merge_order_tables_to_sqlite.py"
if not exist "%PY_SCRIPT%" (
  echo [ERROR] Missing script: "%PY_SCRIPT%"
  echo [ERROR] Missing script>>"%LOG%"
  dir >>"%LOG%" 2>>&1
  echo [INFO] Log: "%LOG%"
  popd
  pause
  exit /b 1
)

REM ---- Params ----
set "SQLITE_DB=%CD%\yard_data.db"
set "AM_TABLE=oracle_AM_ORDER_ITEM_T"
set "POP_TABLE=oracle_POP_PRODUCTION_T"
set "OUT_TABLE=oracle_ORDER_MERGED_T"

echo ==================================================
echo [INFO] Running merge with:
echo   SQLITE_DB=%SQLITE_DB%
echo   AM_TABLE=%AM_TABLE%
echo   POP_TABLE=%POP_TABLE%
echo   OUT_TABLE=%OUT_TABLE%
echo   SCRIPT=%PY_SCRIPT%
echo ==================================================
echo.

echo [INFO] Running python now...
echo [INFO] Running python now...>>"%LOG%"

REM ---- Run and show output live + save to log ----
powershell -NoProfile -Command ^
  "& '%VENV_PY%' '%PY_SCRIPT%' --sqlite-db '%SQLITE_DB%' --am-table '%AM_TABLE%' --pop-table '%POP_TABLE%' --out-table '%OUT_TABLE%' --prefix-am 'am_' --prefix-pop 'pop_' --join-key-out 'ORDER_ID' ALL --loop 300 2>&1 | Tee-Object -FilePath '%LOG%' -Append"

set "RC=%ERRORLEVEL%"
echo.
echo [INFO] Python exit code: %RC%
echo [INFO] Python exit code: %RC%>>"%LOG%"
echo [INFO] Log is here: "%LOG%"
echo.

popd
pause
exit /b %RC%