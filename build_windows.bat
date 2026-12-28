@echo off
rem Build the standalone Windows app. Needs 64-bit Python 3.12 or 3.13 and an internet connection.
setlocal
cd /d "%~dp0"
set "PY="
for %%V in (3.12 3.13) do if not defined PY (py -%%V -c "import sys" >nul 2>&1 && set "PY=py -%%V")
if not defined PY (
  echo Python 3.12 or 3.13 was not found. Install it from python.org and try again.
  pause
  exit /b 1
)
%PY% -m venv build_env || goto fail
build_env\Scripts\python -m pip install -r requirements-windows.txt || goto fail
build_env\Scripts\python -m PyInstaller --noconfirm mrm.spec || goto fail
echo.
echo Done: %cd%\dist\MRMPeakEditor\MRMPeakEditor.exe
pause
exit /b 0
:fail
echo.
echo Build failed. Please copy the messages above.
pause
exit /b 1
