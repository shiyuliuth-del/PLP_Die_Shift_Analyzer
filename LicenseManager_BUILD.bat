@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
echo Building LicenseManager with your existing Windows Python environment...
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
if not defined DSA_PYTHON goto failed
"%DSA_PYTHON%" -c "import sys" >nul 2>&1 || goto failed
set "DSA_VER="
for /f "usebackq delims=" %%V in (`""%DSA_PYTHON%" -m die_shift_studio.dependencies --version 2>nul"`) do set "DSA_VER=%%V"
"%DSA_PYTHON%" -m PyInstaller --clean --noconfirm --workpath "%~dp0build_admin" --distpath "%~dp0dist_admin" "%~dp0LicenseManager\LicenseManager.spec" || goto failed
if defined DSA_VER (
    if not exist "%~dp0dist_admin\LicenseManager_%DSA_VER%.exe" goto failed
    echo Ready: "%~dp0dist_admin\LicenseManager_%DSA_VER%.exe"
    if not defined CI pause
    exit /b 0
)
set "LM_EXE="
for /f "eol=: delims=" %%F in ('dir /b /a-d /o-d "%~dp0dist_admin\LicenseManager_V*.exe" 2^>nul') do if not defined LM_EXE set "LM_EXE=%~dp0dist_admin\%%F"
if not defined LM_EXE if exist "%~dp0dist_admin\LicenseManager.exe" set "LM_EXE=%~dp0dist_admin\LicenseManager.exe"
if not defined LM_EXE goto failed
echo Ready: "%LM_EXE%"
if not defined CI pause
exit /b 0
:failed
echo LicenseManager build failed. The Python environment needs PyInstaller, cryptography and PyQt6 or PyQt5.
echo Set DIE_SHIFT_PYTHON to its python.exe if needed.
if not defined CI pause
exit /b 1
