@echo off
setlocal
cd /d "%~dp0"

py -3.11 -m venv .venv
if errorlevel 1 goto error
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
if errorlevel 1 goto error
pip install -r requirements.txt pyinstaller
if errorlevel 1 goto error
pyinstaller --noconfirm --clean --windowed --name VoiceBridge --collect-all imageio_ffmpeg --collect-all sounddevice app.py
if errorlevel 1 goto error

echo.
echo Build complete: dist\VoiceBridge\VoiceBridge.exe
pause
exit /b 0

:error
echo Build failed. Review the error messages above.
pause
exit /b 1
