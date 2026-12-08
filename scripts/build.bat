@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0\.."

set PY_EXE=.\DA\Scripts\python.exe
if not exist "%PY_EXE%" (
    set PY_EXE=python
)

echo [1/3] Running import check...
"%PY_EXE%" scripts\check_imports.py
if errorlevel 1 exit /b 1

echo [2/3] Building Nuitka standalone distribution...
"%PY_EXE%" scripts\build_helpers\build_nuitka.py %*
if errorlevel 1 exit /b 1

echo [3/3] Building Inno Setup installer...
"%PY_EXE%" scripts\build_helpers\build_installer.py
if errorlevel 1 exit /b 1

echo Build and installer generation succeeded.
endlocal
