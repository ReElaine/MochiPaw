@echo off
chcp 65001 >nul
setlocal
set "PATH=%APPDATA%\npm;%PATH%"
echo [AutoArkKnights] Starting DeepSeek Harness (web profile with AutoArkKnights MCP)...
call "%APPDATA%\npm\dsh.cmd" web %*
endlocal
