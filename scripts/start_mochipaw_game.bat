@echo off
chcp 65001 >nul
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv not found. Please set up the virtual environment first.
    pause
    exit /b 1
)

set "CFG=%~1"
if /I "%CFG%"=="-c" set "CFG=%~2"
if /I "%CFG%"=="--config" set "CFG=%~2"
if "%CFG%"=="" set "CFG=data\configs\config_game.yaml"

echo ============================================================
echo   MochiPaw GameHub - Single-Instance Local Game MCP Server
echo ============================================================
".venv\Scripts\python.exe" -m mochipaw game -c "%CFG%"
pause
