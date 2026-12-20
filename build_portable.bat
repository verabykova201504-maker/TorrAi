@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === TorrAi portable build ===
powershell -ExecutionPolicy Bypass -File "tools\build_portable.ps1" %*
if errorlevel 1 (
  echo.
  echo Build failed.
  pause
  exit /b 1
)
echo.
echo Done. See dist\TorrAi\TorrAi.exe
pause
