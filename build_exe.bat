@echo off
rem Builds dist\GoogleHomeNotify.exe (one file, no console window).
cd /d "%~dp0"
".venv\Scripts\python.exe" -m pip install -q pyinstaller
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --onefile --windowed --name GoogleHomeNotify ^
  --collect-submodules winrt --collect-submodules zeroconf ^
  --collect-submodules speech_recognition --hidden-import pyaudio gui.py
echo.
echo Done: dist\GoogleHomeNotify.exe
pause
