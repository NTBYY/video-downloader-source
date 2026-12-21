@echo off
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "tools\update_build.ps1"
echo.
echo Done. If you see errors above, screenshot them.
pause
