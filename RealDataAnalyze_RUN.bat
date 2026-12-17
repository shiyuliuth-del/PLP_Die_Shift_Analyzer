@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set "RDA_EXE="
call :find_exe "%~dp0"
if not defined RDA_EXE call :find_exe "%~dp0dist\"
if defined RDA_EXE (
    for %%E in ("%RDA_EXE%") do start "" /d "%%~dpE." "%%~fE" %*
    exit /b
)
if not exist "%~dp0RealDataAnalyse\main.py" (
    echo RealDataAnalyse_V*.exe and RealDataAnalyse\main.py were not found next to the launcher.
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
"%DSA_PYTHON%" -m die_shift_studio.launch_source "%~dp0RealDataAnalyse\main.py" %*
exit /b
:find_exe
set "RDA_DIR=%~1"
set "RDA_BEST_NUM=-1"
if not exist "%RDA_DIR%" exit /b
for /f "eol=: delims=" %%F in ('dir /b /a-d "%RDA_DIR%RealDataAnalyse_V*.exe" 2^>nul') do call :pick_exe "%RDA_DIR%%%F" "%%~nF"
if not defined RDA_EXE if exist "%RDA_DIR%RealDataAnalyse.exe" set "RDA_EXE=%RDA_DIR%RealDataAnalyse.exe"
exit /b
:pick_exe
set "RDA_CAND=%~1"
set "RDA_STEM=%~2"
if /i not "%RDA_STEM:~0,17%"=="RealDataAnalyse_V" exit /b
set "RDA_NUM=%RDA_STEM:~17%"
if "%RDA_NUM%"=="" exit /b
set "RDA_BAD="
for /f "eol=: delims=0123456789" %%X in ("%RDA_NUM%") do set "RDA_BAD=1"
if defined RDA_BAD exit /b
set "RDA_TRIM="
for /f "eol=: tokens=* delims=0" %%Z in ("%RDA_NUM%") do set "RDA_TRIM=%%Z"
if not defined RDA_TRIM set "RDA_TRIM=0"
if not "%RDA_TRIM:~9%"=="" exit /b
set "RDA_VAL="
set /a "RDA_VAL=%RDA_TRIM%" 2>nul
if not defined RDA_VAL exit /b
if %RDA_VAL% GTR %RDA_BEST_NUM% (
    set "RDA_BEST_NUM=%RDA_VAL%"
    set "RDA_EXE=%RDA_CAND%"
)
exit /b
