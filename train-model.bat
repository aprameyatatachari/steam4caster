@echo off
rem Interactive model training. Double-click, or run from any terminal.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\train-model.ps1"
echo.
pause
