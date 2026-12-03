@echo off
cd /d "%~dp0"
py -3 anti_afk.py
if errorlevel 1 pause
