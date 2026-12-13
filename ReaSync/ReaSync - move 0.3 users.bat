@echo off
setlocal EnableExtensions DisableDelayedExpansion
title ReaSync - move 0.3 users to the new server
cd /d "%~dp0"
echo.
echo  Run this on the PC that used to HOST ReaSync 0.3 (port 9339).
echo  Close your old ReaSync bridge window first.
echo.
echo  Your friends then connect with their OLD pairing code, accept the update
echo  in their ReaSync window, and are moved to the new server automatically.
echo.
call :find_python
if not defined PY (
  echo Python 3 wasn't found - run ReaSync.bat once first.
  goto :end
)
set "RES=%APPDATA%\REAPER"
if exist "%~dp0..\..\reaper.ini" for %%R in ("%~dp0..\..") do set "RES=%%~fR"
set /p "SCODE=Server code (SRV-..., from: sudo reasync code): "
set /p "PCODE=Project code everyone should go into: "
"%PY%" %PYFLAG% "%~dp0reasync_migrate.py" --server-code "%SCODE%" --project "%PCODE%" --dir "%RES%\ReaSync"
:end
echo.
pause
exit /b 0

rem ---------------------------------------------------------------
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

