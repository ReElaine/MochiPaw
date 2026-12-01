@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0\.."
if "%MCP_HOST%"=="" set "MCP_HOST=127.0.0.1"
if "%MCP_PORT%"=="" set "MCP_PORT=8765"
echo [AutoArkKnights] Starting Streamable HTTP MCP Server on http://%MCP_HOST%:%MCP_PORT%/mcp ...
if "%MCP_AUTH_TOKEN%"=="" (
  echo [WARN] MCP_AUTH_TOKEN is empty; only bind to 127.0.0.1 unless you set MCP_AUTH_TOKEN.
)
".venv\Scripts\python.exe" -m autoarkknights mcp -c config.yaml --transport http --host %MCP_HOST% --port %MCP_PORT% %*
endlocal
