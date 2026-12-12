@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
"%~dp0.venv-coordination\Scripts\python.exe" -X utf8 -B "%~dp0app\start_presentation_demo.py"
if errorlevel 1 pause
