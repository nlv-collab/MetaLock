@echo off
chcp 65001 >nul
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
  python -c "import webview" >nul 2>nul
  if not errorlevel 1 (
    start "" pythonw app.py
    exit /b
  )
)
python app.py
if errorlevel 1 (
  echo.
  echo Не удалось запустить. Проверь, что Python установлен и при установке стояла галочка "Add python.exe to PATH".
  pause
)
