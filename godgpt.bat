@echo off
setlocal EnableDelayedExpansion
set "HERE=%~dp0"
set "PYTHONPATH=%HERE%"

rem ---- find a Python 3.10+ -------------------------------------------------
rem PYY holds the command line to use; for paths with spaces it includes the
rem quotes itself, so "%PYY% -m godgpt ..." style expansion always works.
set "PYY="

python -c "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
if not errorlevel 1 set "PYY=python"

if not defined PYY py -3 -c "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
if not errorlevel 1 if not defined PYY set "PYY=py -3"

set "STOREPY=%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe"
if defined PYY goto run
"%STOREPY%" -c "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul
if not errorlevel 1 set PYY="%STOREPY%"

if defined PYY goto run
echo [godgpt] No Python 3.10+ found: tried "python", "py -3" and the Microsoft Store build. 1>&2
echo [godgpt] Install Python 3.10+ or see the Troubleshooting section of README.md. 1>&2
exit /b 1

:run
rem Leave the delayed-expansion scope (! in prompts would be eaten) but keep the
rem environment we set for the child process.
endlocal & set "PYTHONPATH=%PYTHONPATH%" & set "PYY=%PYY%"
%PYY% -m godgpt %*
exit /b %ERRORLEVEL%
