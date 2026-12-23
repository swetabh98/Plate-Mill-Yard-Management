@echo off
setlocal EnableExtensions DisableDelayedExpansion
TITLE Plateyard EF Rebuild Server

:: Keep your existing GEMINI_API_KEY configuration here.
:: Do not change your existing Gemini configuration.

:: Use the existing project directory, even when this BAT is launched elsewhere.
cd /d "D:\Private\Swetabh\plateyard_ef_rebuild (2)\plateyard_ef_rebuild"
if errorlevel 1 goto :startup_failed

:: Shared PostgreSQL and WhatsApp settings.
:: The standalone Loading Point reporter reads this same file automatically.
if not exist "yard_runtime.env" (
    echo ERROR: yard_runtime.env is missing from the project directory.
    goto :startup_failed
)
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("yard_runtime.env") do set "%%A=%%B"

echo ==========================================
echo Checking Virtual Environment...
echo ==========================================

:: Create the existing virtual environment if its interpreter is missing.
if not exist "venv\Scripts\python.exe" (
    echo Virtual environment not found. Creating one now...
    python -m venv venv
    if errorlevel 1 goto :startup_failed
    echo Environment created.
)

:: Activate the same environment for every install and the main application.
call "venv\Scripts\activate.bat"
if errorlevel 1 goto :startup_failed

echo.
echo ==========================================
echo Checking and Installing Dependencies...
echo ==========================================

:: Preserve the existing dependency installation steps.
python -m pip install --upgrade pip
if errorlevel 1 goto :startup_failed

python -m pip install waitress
if errorlevel 1 goto :startup_failed

python -m pip install -r requirements.txt
if errorlevel 1 goto :startup_failed

:: Existing PDF packages plus the Loading Point Excel writer.
python -m pip install reportlab pypdf openpyxl
if errorlevel 1 goto :startup_failed

echo.
echo ==========================================
echo Starting Python Application...
echo ==========================================

:: Main application and its existing integrated report schedules.
python app.py

:: Keep the window open if the app exits or crashes.
pause
exit /b

:startup_failed
echo.
echo Startup stopped because a required setup step failed. See the error above.
pause
exit /b 1
