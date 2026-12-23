@echo off
setlocal EnableExtensions EnableDelayedExpansion

REM ============================================================
REM Plateyard EF - resilient runner (Zscaler SSL + auto-restart)
REM  - Auto-installs certifi + requests if missing
REM ============================================================

REM 1) Go to specific folder
cd /d "D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild"

REM 2) Activate venv
echo.
echo [INFO] Activating virtual environment...
if exist "venv\Scripts\activate.bat" (
    call "venv\Scripts\activate.bat"
) else (
    echo [ERROR] venv activation script not found: venv\Scripts\activate.bat
    pause
    exit /b 1
)

REM 3) Paths
set "ZSCALER_CER=C:\Users\swetabh.sinha_jindal\zscaler_root.cer"
set "BUNDLE_DIR=C:\Users\swetabh.sinha_jindal\yard"
set "BUNDLE_PEM=%BUNDLE_DIR%\ca_bundle.pem"

REM 4) Ensure bundle dir exists
if not exist "%BUNDLE_DIR%" (
    mkdir "%BUNDLE_DIR%" >nul 2>&1
)

REM 5) Build CA bundle (certifi + zscaler)
echo.
echo [INFO] Building CA bundle...
if not exist "%ZSCALER_CER%" (
    echo [ERROR] Zscaler certificate not found at:
    echo          %ZSCALER_CER%
    echo [HINT]  Export "Zscaler Root CA" as Base-64 .CER and place it there.
    pause
    exit /b 1
)

REM ---- Ensure certifi exists (auto-install if missing) ----
set "CERTIFI_PEM="
python -c "import certifi; print(certifi.where())" >nul 2>&1
if errorlevel 1 (
    echo [WARN] certifi not found in venv. Installing...
    pip install certifi
    if errorlevel 1 (
        echo [ERROR] Failed to install certifi.
        pause
        exit /b 1
    )
)

for /f "delims=" %%i in ('python -c "import certifi; print(certifi.where())"') do set "CERTIFI_PEM=%%i"

if not exist "%CERTIFI_PEM%" (
    echo [ERROR] certifi bundle not found at:
    echo          %CERTIFI_PEM%
    pause
    exit /b 1
)

REM Copy certifi bundle fresh, then append Zscaler root
copy /y "%CERTIFI_PEM%" "%BUNDLE_PEM%" >nul
type "%ZSCALER_CER%" >> "%BUNDLE_PEM%"

REM Quick sanity check: bundle contains PEM markers
findstr /c:"BEGIN CERTIFICATE" "%BUNDLE_PEM%" >nul
if errorlevel 1 (
    echo [ERROR] CA bundle does not contain PEM certificates.
    echo [FIX]    Convert Zscaler cert to PEM with:
    echo          certutil -encode "%ZSCALER_CER%" "%BUNDLE_DIR%\zscaler_root.pem"
    echo          then change ZSCALER_CER to that .pem file.
    pause
    exit /b 1
)

REM 6) Set env var so requests uses the bundle
set "REQUESTS_CA_BUNDLE=%BUNDLE_PEM%"
echo [INFO] REQUESTS_CA_BUNDLE=%REQUESTS_CA_BUNDLE%

REM 7) Optional: install/update requirements
echo.
echo [INFO] Ensuring dependencies (optional)...
pip install -r requirements.txt --upgrade

REM ---- Ensure requests exists (auto-install if missing) ----
python -c "import requests" >nul 2>&1
if errorlevel 1 (
    echo [WARN] requests not found in venv. Installing...
    pip install requests
    if errorlevel 1 (
        echo [ERROR] Failed to install requests.
        pause
        exit /b 1
    )
)

REM 8) Smoke test SSL before starting server (fast fail)
echo.
echo [INFO] Testing TLS to docs.google.com...
python -c "import os,requests; print('bundle=',os.getenv('REQUESTS_CA_BUNDLE')); r=requests.get('https://docs.google.com',timeout=10); print('status=',r.status_code)"
if errorlevel 1 (
    echo [ERROR] TLS test failed. Not starting server.
    pause
    exit /b 1
)

REM 9) Run forever: restart app if it exits
echo.
echo [INFO] Starting Plateyard (auto-restart enabled)...
echo [INFO] Press CTRL+C to stop this runner.
echo.

:LOOP
echo ------------------------------------------------------------
echo [INFO] Launching app.py at %DATE% %TIME%
echo ------------------------------------------------------------
python app.py

REM If python exits, restart after a short delay
echo.
echo [WARN] app.py exited (crash/stop) at %DATE% %TIME%
echo [INFO] Restarting in 5 seconds...
timeout /t 5 /nobreak >nul
goto :LOOP