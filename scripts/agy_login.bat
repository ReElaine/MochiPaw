@echo off
chcp 65001 >nul
cd /d "%~dp0.."

for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "$p=Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -ErrorAction SilentlyContinue; if($p -and $p.ProxyEnable -eq 1 -and $p.ProxyServer){ $s=$p.ProxyServer.Trim(); if($s -notmatch '://'){ $s='http://'+$s }; Write-Output $s }"`) do (
    set "HTTP_PROXY=%%P"
    set "HTTPS_PROXY=%%P"
    echo [Proxy] Detected Windows system proxy: %%P
)
set "NO_PROXY=127.0.0.1,localhost,::1"

set "AGY_EXE=%LOCALAPPDATA%\agy\bin\agy.exe"
if exist "%AGY_EXE%" (
    "%AGY_EXE%" %*
) else (
    agy %*
)
