@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" "%~dp0publicar_release.py" %*
if errorlevel 1 pause
