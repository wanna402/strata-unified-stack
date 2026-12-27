@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
where python >nul 2>nul || (echo [ERROR] Python 3.10+ not found in PATH & pause & exit /b 1)
python "%~dp0stop_services.py"
pause
