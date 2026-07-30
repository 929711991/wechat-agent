@echo off
chcp 65001 >nul
title wechat-agent stop

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop.ps1" -Interactive
exit /b %ERRORLEVEL%
