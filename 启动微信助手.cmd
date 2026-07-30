@echo off
chcp 65001 >nul
title wechat-agent

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start.ps1" -Interactive
exit /b %ERRORLEVEL%
