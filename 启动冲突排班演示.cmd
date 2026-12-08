@echo off
setlocal
chcp 65001 >nul
"%~dp0.venv-coordination\Scripts\python.exe" -X utf8 -B "%~dp0app\start_conflict_demo.py"
if errorlevel 1 pause
