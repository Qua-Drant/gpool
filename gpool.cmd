@echo off
setlocal
rem gpool one-step launcher: runs Start-GeminiPool.ps1 without changing the PowerShell execution policy.
rem Clear PSModulePath inherited from PowerShell 7 so Windows PowerShell 5.1 loads its own modules.
set "PSModulePath="
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-GeminiPool.ps1" %*
exit /b %ERRORLEVEL%
