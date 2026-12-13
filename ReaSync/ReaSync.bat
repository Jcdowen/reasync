@echo off
setlocal EnableExtensions DisableDelayedExpansion
title ReaSync
cd /d "%~dp0"

echo.
echo  ===============================
echo   ReaSync
echo  ===============================
echo.

if not exist "%~dp0ReaSync.lua" goto :missing_files
if not exist "%~dp0reasync_bridge.py" goto :missing_files
if not exist "%~dp0reasync_launcher.py" goto :missing_files

rem ---------------------------------------------------------------
rem 1. Find REAPER (program + resource folder)
rem ---------------------------------------------------------------
set "REAPEREXE="
for %%P in ("%ProgramFiles%\REAPER (x64)\reaper.exe" "%ProgramFiles%\REAPER\reaper.exe" "%ProgramFiles(x86)%\REAPER\reaper.exe" "%LOCALAPPDATA%\Programs\REAPER\reaper.exe") do (
  if not defined REAPEREXE if exist "%%~P" set "REAPEREXE=%%~P"
)
if not defined REAPEREXE (
  for /f "tokens=2,*" %%a in ('reg query "HKLM\SOFTWARE\REAPER" /ve 2^>nul ^| find "REG_"') do (
    if exist "%%b\reaper.exe" set "REAPEREXE=%%b\reaper.exe"
  )
)
if not defined REAPEREXE (
  echo Could not find reaper.exe automatically.
  set /p "REAPEREXE=Drag reaper.exe into this window and press Enter: "
)
set "REAPEREXE=%REAPEREXE:"=%"
if not exist "%REAPEREXE%" (
  echo reaper.exe not found at "%REAPEREXE%".
  goto :fail
)
for %%F in ("%REAPEREXE%") do set "REAPERDIR=%%~dpF"

rem Portable installs keep reaper.ini next to reaper.exe
set "RES="
if exist "%REAPERDIR%reaper.ini" set "RES=%REAPERDIR:~0,-1%"
if not defined RES if exist "%APPDATA%\REAPER\reaper.ini" set "RES=%APPDATA%\REAPER"
if not defined RES (
  echo REAPER's settings folder wasn't found. Start REAPER once, close it, then run this again.
  goto :fail
)
echo  REAPER:          %REAPEREXE%
echo  Settings folder: %RES%

rem ---------------------------------------------------------------
rem 2. Find or install Python 3
rem ---------------------------------------------------------------
call :find_python
if defined PY goto :have_python
echo.
echo Python 3 is not installed. It's needed for the network bridge.
choice /c YN /m "Install Python 3.12 now with winget"
if errorlevel 2 goto :need_python
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
call :find_python
if not defined PY goto :need_python
:have_python

rem ---------------------------------------------------------------
rem 3. Installed (Program Files)? Then just open it. If not, the launcher installs it.
rem ---------------------------------------------------------------
set "PYW=%PY%"
for %%F in ("%PY%") do (
  if /i "%%~nxF"=="py.exe" if exist "%%~dpFpyw.exe" set "PYW=%%~dpFpyw.exe"
  if /i "%%~nxF"=="python.exe" if exist "%%~dpFpythonw.exe" set "PYW=%%~dpFpythonw.exe"
)
"%PY%" %PYFLAG% -c "import tkinter" >nul 2>nul
if errorlevel 1 (
  echo.
  echo Your Python is missing its window toolkit ^(tkinter^).
  echo Reinstall Python from https://www.python.org/downloads/ with "tcl/tk" ticked.
  goto :fail
)
set "INSTALLED=%ProgramFiles%\ReaSync\reasync_launcher.py"
if exist "%INSTALLED%" if /i not "%~dp0"=="%ProgramFiles%\ReaSync\" (
  echo  ReaSync is installed - opening it.
  start "" "%PYW%" %PYFLAG% "%INSTALLED%" --reaper "%REAPEREXE%"
  exit /b 0
)
if exist "%INSTALLED%" (
  start "" "%PYW%" %PYFLAG% "%INSTALLED%" --reaper "%REAPEREXE%"
  exit /b 0
)
echo.
echo  Installing ReaSync (Program Files, Start menu, desktop shortcut).
echo  Windows will ask for permission. REAPER needs to be closed.
start "" "%PYW%" %PYFLAG% "%~dp0reasync_launcher.py" --install --reaper "%REAPEREXE%" --res "%RES%"
timeout /t 5 >nul
exit /b 0

:find_python
set "PY="
set "PYFLAG="
for %%P in ("%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" "%SystemRoot%\py.exe") do (
  if not defined PY if exist "%%~P" (
    "%%~P" -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul && set "PY=%%~P"
  )
)
if defined PY set "PYFLAG=-3"
if defined PY exit /b 0
for /f "delims=" %%E in ('where python 2^>nul') do (
  if not defined PY (
    "%%E" -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul && set "PY=%%E"
  )
)
if defined PY exit /b 0
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
  if exist "%%D\python.exe" set "PY=%%D\python.exe"
)
exit /b 0

:need_python
echo.
echo Install Python 3 from https://www.python.org/downloads/
echo (tick "Add python.exe to PATH"), then run this again.
goto :fail

:missing_files
echo Keep ReaSync.bat in the same folder as ReaSync.lua, reasync_bridge.py and reasync_launcher.py
echo (unzip the whole ReaSync folder first).
goto :fail

:fail
echo.
pause
exit /b 1
