@echo off
rem Compatibility shim -> start_stack.bat --gateway-only
call "%~dp0start_stack.bat" --gateway-only %*
