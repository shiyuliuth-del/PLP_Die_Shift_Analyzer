@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
for %%E in ("%~dp0RealDataAnalyse.exe" "%~dp0dist\RealDataAnalyse.exe") do if exist "%%~fE" (
    start "" /d "%%~dpE." "%%~fE" %*
    exit /b
)
if not exist "%~dp0RealDataAnalyse\main.py" (
    echo RealDataAnalyse.exe and RealDataAnalyse\main.py were not found next to the launcher.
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
