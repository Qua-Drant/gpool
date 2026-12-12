@echo off
rem gpool one-step launcher: runs Start-GeminiPool.ps1 without changing the PowerShell execution policy.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-GeminiPool.ps1" %*
exit /b %ERRORLEVEL%
