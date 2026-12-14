@echo off
cd /d "%~dp0"
if exist "dist\AntiAFK.exe" (
  start "" "dist\AntiAFK.exe"
  exit /b 0
)
cargo run --release
if errorlevel 1 pause
