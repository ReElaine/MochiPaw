@echo off
chcp 65001 >nul
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv not found. Please set up the virtual environment first.
    pause
    exit /b 1
)

echo ============================================================
echo   AutoArkKnights x Antigravity CLI (agy) + QQ Official Bot
echo ============================================================
echo [1/2] Syncing AGY plugin & CLI MCP permissions...
".venv\Scripts\python.exe" -m autoarkknights install-agy-plugin -c config.yaml
if errorlevel 1 (
    echo [WARN] Plugin install returned non-zero; continuing startup...
)

echo [2/2] Starting resident QQ Official Bot + Local HTTP MCP + On-Demand AGY Bridge...
".venv\Scripts\python.exe" -m autoarkknights agy-qq -c config.yaml
pause
