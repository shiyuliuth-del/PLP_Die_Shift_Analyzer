@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
rem DSA_DEBUG=1 runs the source checkout in this console and skips the licence
rem check, so a development machine needs no signed .lic file.
if defined DSA_DEBUG set "DIESHIFT_SKIP_LICENSE=1"
if defined DSA_DEBUG echo [debug] Licence bypass: DIESHIFT_SKIP_LICENSE=1
for %%E in ("%~dp0Die_Shift_Analyze.exe" "%~dp0dist\Die_Shift_Analyze.exe") do if exist "%%~fE" (
    start "" /d "%%~dpE." "%%~fE" %*
    exit /b
)
if not exist "%~dp0main.py" (
    echo Die_Shift_Analyze.exe and main.py were not found next to the launcher.
    if not defined CI pause
    exit /b 1
)
set "DSA_PYTHON=%DIE_SHIFT_PYTHON%"
if defined DSA_PYTHON goto selected
if defined VIRTUAL_ENV if exist "%VIRTUAL_ENV%\Scripts\python.exe" set "DSA_PYTHON=%VIRTUAL_ENV%\Scripts\python.exe"
if not defined DSA_PYTHON if exist "%~dp0.venv\Scripts\python.exe" set "DSA_PYTHON=%~dp0.venv\Scripts\python.exe"
if not defined DSA_PYTHON for /f "delims=" %%P in ('python -c "import sys; print(sys.executable)" 2^>nul') do set "DSA_PYTHON=%%P"
if not defined DSA_PYTHON for /f "delims=" %%P in ('py -c "import sys; print(sys.executable)" 2^>nul') do set "DSA_PYTHON=%%P"
:selected
if not exist "%DSA_PYTHON%" (
    echo Python was not found. Set DIE_SHIFT_PYTHON to the existing python.exe.
    if not defined CI pause
    exit /b 1
)
if defined DSA_DEBUG goto debug
for %%P in ("%DSA_PYTHON%") do if exist "%%~dpPpythonw.exe" set "DSA_PYTHON=%%~dpPpythonw.exe"
start "" "%DSA_PYTHON%" "%~dp0main.py" %*
exit /b
:debug
echo [debug] Python: %DSA_PYTHON%
if defined DIE_SHIFT_KLAYOUT echo [debug] KLayout: %DIE_SHIFT_KLAYOUT%
echo [debug] Running main.py in this console; close the window to stop the app.
"%DSA_PYTHON%" "%~dp0main.py" %*
if not errorlevel 1 exit /b 0
echo.
echo [debug] Startup failed; see the Python output above.
if exist "%~dp0startup-error.log" (
    echo ---- startup-error.log ----
    type "%~dp0startup-error.log"
)
pause
exit /b 1
