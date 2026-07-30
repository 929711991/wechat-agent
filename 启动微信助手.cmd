@echo off
setlocal
title wechat-agent

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start.ps1"
set "WECHAT_AGENT_EXIT=%ERRORLEVEL%"

if not "%WECHAT_AGENT_EXIT%"=="0" (
    echo.
    echo Startup failed. Check the messages above and logs\app.log.
    pause
)

endlocal & exit /b %WECHAT_AGENT_EXIT%
