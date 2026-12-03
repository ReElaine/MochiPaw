@echo off
chcp 65001 >nul
setlocal
set "PATH=%APPDATA%\npm;%PATH%"
echo [MochiPaw] Starting DeepSeek Harness (web profile with MochiPaw MCP)...
call "%APPDATA%\npm\dsh.cmd" web %*
endlocal
