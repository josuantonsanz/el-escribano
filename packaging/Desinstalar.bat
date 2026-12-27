@echo off
setlocal
set "APP=El escribano"
if exist "%USERPROFILE%\Desktop\%APP%.lnk" del "%USERPROFILE%\Desktop\%APP%.lnk"
if exist "%USERPROFILE%\Desktop\Cohere Transcribe.lnk" del "%USERPROFILE%\Desktop\Cohere Transcribe.lnk"
if exist "%APPDATA%\Microsoft\Windows\Start Menu\Programs\%APP%.lnk" del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\%APP%.lnk"
if exist "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Cohere Transcribe.lnk" del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Cohere Transcribe.lnk"
echo Se han eliminado los accesos directos de %APP%.
echo Para terminar de desinstalar, borra esta carpeta:
echo   "%~dp0"
pause
