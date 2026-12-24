@echo off
rem Builds dist\GTA6ModManager.exe. Double-click this file, or run it from a command window.
rem Needs Python 3.9 or newer from python.org. PyInstaller is downloaded into the build folder,
rem so nothing is added to your own Python. Add "nopause" to close without waiting for a key.
setlocal
cd /d "%~dp0"
set "RESULT=1"
set "VPY=build\venv\Scripts\python.exe"

set "PY=py -3"
%PY% -c "" >nul 2>&1
if not errorlevel 1 goto found
set "PY=python"
%PY% -c "" >nul 2>&1
if not errorlevel 1 goto found
echo Python wasn't found. Install it from https://www.python.org/downloads/ and run this again.
goto end

:found
%PY% -c "import sys, tkinter, venv; sys.exit(sys.version_info < (3, 9))" >nul 2>&1
if not errorlevel 1 goto ready
echo This needs Python 3.9 or newer with "tcl/tk and IDLE" ticked in its installer.
echo Get it from https://www.python.org/downloads/ and run this again.
goto end

:ready
echo Setting up the build tools. The first time takes a minute or two...
%PY% -m venv --clear build\venv
if errorlevel 1 goto failed
"%VPY%" -m pip install --quiet --disable-pip-version-check "pyinstaller>=6"
if errorlevel 1 goto failed

echo Building the app...
"%VPY%" build_files.py build
if errorlevel 1 goto failed
"%VPY%" -m PyInstaller --noconfirm --clean --log-level WARN --onefile --windowed --name GTA6ModManager --icon "%CD%\build\icon.ico" --version-file "%CD%\build\version.txt" --add-data "%CD%\build\7zip;7zip" --add-data "%CD%\build\tkdnd;tkdnd" --distpath dist --workpath build --specpath build gta6_mod_manager.pyw
if errorlevel 1 goto failed

echo.
echo Done. Your app is dist\GTA6ModManager.exe
set "RESULT=0"
goto end

:failed
echo.
echo The build didn't finish. The messages above say why.
echo If GTA 6 Mod Manager is open, close it and try again.

:end
if /i not "%~1"=="nopause" pause
exit /b %RESULT%
