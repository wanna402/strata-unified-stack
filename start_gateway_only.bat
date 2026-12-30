@echo off
cd /d "%~dp0"
if exist "C:\Python312\pythonw.exe" (
  start "" "C:\Python312\pythonw.exe" "%~dp0gateway.py" --host 0.0.0.0 --listen 8081 --target 8083 %*
  exit /b 0
)
where pythonw >nul 2>nul && (
  start "" pythonw "%~dp0gateway.py" --host 0.0.0.0 --listen 8081 --target 8083 %*
  exit /b 0
)
call "%~dp0start_stack.bat" --gateway-only %*
