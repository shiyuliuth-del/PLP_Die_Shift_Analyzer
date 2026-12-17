@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
rem DSA_DEBUG=1 runs the source checkout in this console and skips the licence
rem check, so a development machine needs no signed .lic file.
if defined DSA_DEBUG set "DIESHIFT_SKIP_LICENSE=1"
if defined DSA_DEBUG echo [debug] Licence bypass: DIESHIFT_SKIP_LICENSE=1
set "DSA_EXE="
call :find_exe "%~dp0"
if not defined DSA_EXE call :find_exe "%~dp0dist\"
if defined DSA_EXE (
    for %%E in ("%DSA_EXE%") do start "" /d "%%~dpE." "%%~fE" %*
    exit /b
)
if not exist "%~dp0main.py" (
    echo Die_Shift_Analyze_V*.exe and main.py were not found next to the launcher.
    if not defined CI pause
    exit /b 1
)
set "DSA_PYTHON=%DIE_SHIFT_PYTHON%"
if defined DSA_PYTHON goto selected
if defined VIRTUAL_ENV if exist "%VIRTUAL_ENV%\Scripts\python.exe" set "DSA_PYTHON=%VIRTUAL_ENV%\Scripts\python.exe"
if not defined DSA_PYTHON if exist "%~dp0.venv\Scripts\python.exe" set "DSA_PYTHON=%~dp0.venv\Scripts\python.exe"
if not defined DSA_PYTHON (
    python -c "import sys" >nul 2>&1 && set "DSA_PYTHON=python"
)
if not defined DSA_PYTHON (
    py -c "import sys" >nul 2>&1 && set "DSA_PYTHON=py"
)
:selected
"%DSA_PYTHON%" -c "import sys" >nul 2>&1 || (
    echo Python was not found. Set DIE_SHIFT_PYTHON to the existing python.exe.
    if not defined CI pause
    exit /b 1
)
if defined DSA_DEBUG goto debug
"%DSA_PYTHON%" -m die_shift_studio.launch_source "%~dp0main.py" %*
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
:find_exe
set "DSA_DIR=%~1"
set "DSA_BEST_NUM=-1"
if not exist "%DSA_DIR%" exit /b
for /f "eol=: delims=" %%F in ('dir /b /a-d "%DSA_DIR%Die_Shift_Analyze_V*.exe" 2^>nul') do call :pick_exe "%DSA_DIR%%%F" "%%~nF"
if not defined DSA_EXE if exist "%DSA_DIR%Die_Shift_Analyze.exe" set "DSA_EXE=%DSA_DIR%Die_Shift_Analyze.exe"
exit /b
:pick_exe
set "DSA_CAND=%~1"
set "DSA_STEM=%~2"
if /i not "%DSA_STEM:~0,19%"=="Die_Shift_Analyze_V" exit /b
set "DSA_NUM=%DSA_STEM:~19%"
if "%DSA_NUM%"=="" exit /b
set "DSA_BAD="
for /f "eol=: delims=0123456789" %%X in ("%DSA_NUM%") do set "DSA_BAD=1"
if defined DSA_BAD exit /b
set "DSA_TRIM="
for /f "eol=: tokens=* delims=0" %%Z in ("%DSA_NUM%") do set "DSA_TRIM=%%Z"
if not defined DSA_TRIM set "DSA_TRIM=0"
if not "%DSA_TRIM:~9%"=="" exit /b
set "DSA_VAL="
set /a "DSA_VAL=%DSA_TRIM%" 2>nul
if not defined DSA_VAL exit /b
if %DSA_VAL% GTR %DSA_BEST_NUM% (
    set "DSA_BEST_NUM=%DSA_VAL%"
    set "DSA_EXE=%DSA_CAND%"
)
exit /b
