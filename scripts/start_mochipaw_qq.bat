@echo off
chcp 65001 >nul
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv not found. Please set up the virtual environment first.
    pause
    exit /b 1
)

echo ============================================================
echo   MochiPaw x Agent CLI (AGY / DSH / Codex) + QQ Official Bot
echo ============================================================
echo [1/2] Syncing AGY plugin (skipped automatically when backend is not agy)...
".venv\Scripts\python.exe" -m mochipaw install-agy-plugin -c config.yaml --only-when-agy
if errorlevel 1 (
    echo [WARN] Plugin install returned non-zero; continuing startup...
)

echo [2/2] Starting resident QQ Official Bot + Local HTTP MCP + ACP Bridge...
".venv\Scripts\python.exe" -m mochipaw acp-qq -c config.yaml
pause
