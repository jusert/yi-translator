@echo off
setlocal
cd /d "%~dp0.."
if exist ".venv\Scripts\python.exe" goto usevenv
where py >nul 2>nul
if not %ERRORLEVEL%==0 goto trypython
py -3.12 -c "import sys" >nul 2>nul
if %ERRORLEVEL%==0 goto usepy312
py -3 -c "import sys" >nul 2>nul
if %ERRORLEVEL%==0 goto usepy
goto trypython
:trypython
where python >nul 2>nul
if %ERRORLEVEL%==0 goto usepython
echo Python 3.12+ is required. Install it from https://www.python.org/downloads/ and rerun.
exit /b 1
:usevenv
".venv\Scripts\python.exe" "packaging\oneclick.py" %*
exit /b %ERRORLEVEL%
:usepy312
py -3.12 "packaging\oneclick.py" %*
exit /b %ERRORLEVEL%
:usepy
py -3 "packaging\oneclick.py" %*
exit /b %ERRORLEVEL%
:usepython
python "packaging\oneclick.py" %*
exit /b %ERRORLEVEL%
