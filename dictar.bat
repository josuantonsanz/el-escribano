@echo off
rem Lanza el widget flotante usando el entorno de uv de esta carpeta,
rem con pythonw para que no quede ninguna ventana de terminal abierta.
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" "%~dp0dictado_qt.py" %*
