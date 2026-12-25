@echo off
setlocal
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  py -3.11 -m venv .venv
  if errorlevel 1 goto error
  call .venv\Scripts\activate.bat
  python -m pip install --upgrade pip
  pip install -r requirements.txt
  if errorlevel 1 goto error
)
.venv\Scripts\python.exe app.py
if errorlevel 1 goto error
exit /b 0
:error
echo Could not start VoiceBridge. Make sure Python 3.11 (64-bit) is installed.
pause
exit /b 1
