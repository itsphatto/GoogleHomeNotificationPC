@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" notify_home.py %*
pause
