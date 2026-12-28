@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0gen_link.ps1" %*
