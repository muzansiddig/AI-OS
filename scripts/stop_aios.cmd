@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop_aios.ps1" %*
