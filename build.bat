@echo off
setlocal
title Build - The Plains Patcher
echo ==========================================
echo          THE PLAINS PATCHER
echo ==========================================
echo Compilation...
python -m PyInstaller --noconfirm --clean --onefile --windowed --name ThePlainsPatcher ThePlainsPatcher.py
if errorlevel 1 (
  echo La compilation a echoue.
  pause
  exit /b 1
)
echo.
echo Termine : dist\ThePlainsPatcher.exe
pause
