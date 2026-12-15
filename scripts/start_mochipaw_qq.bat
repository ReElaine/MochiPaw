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
if "%CFG%"=="" set "CFG=config.yaml"

echo ============================================================
echo   MochiPaw x Agent CLI (AGY / DSH / Codex) + QQ Official Bot
echo ============================================================
echo [1/2] Syncing AGY plugin (skipped when backend != agy or agy_plugin_sync=false)...
".venv\Scripts\python.exe" -m mochipaw install-agy-plugin -c "%CFG%" --only-when-agy
if errorlevel 1 (
    echo [WARN] Plugin install returned non-zero; continuing startup...
)

echo [2/2] Starting resident QQ Official Bot + Local HTTP MCP + ACP Bridge...
".venv\Scripts\python.exe" -m mochipaw acp-qq -c "%CFG%"
pause
