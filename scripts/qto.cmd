@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "OPENQTO_HOME=%LOCALAPPDATA%\openqto"
set "VENV_QTO=%OPENQTO_HOME%\venv\Scripts\openqto.exe"
set "PATH=%OPENQTO_HOME%\bin;%OPENQTO_HOME%\tools\libredwg;%PATH%"

if not exist "%VENV_QTO%" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%bootstrap.ps1" 1>&2
)
"%VENV_QTO%" %*
