@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Собираю MetaLock.exe. Это займёт 1-3 минуты, окно не закрывай.
echo.
python --version >nul 2>nul
if errorlevel 1 (
  echo Python не найден. Поставь его с python.org и отметь "Add python.exe to PATH".
  pause
  exit /b 1
)
python -m pip install --upgrade pyinstaller pywebview
if errorlevel 1 goto fail
python -m PyInstaller --noconfirm --clean --onefile --windowed --name MetaLock --icon icon.ico --add-data "ui.html;." app.py
if errorlevel 1 goto fail
copy /y "dist\MetaLock.exe" "MetaLock.exe" >nul
if errorlevel 1 goto fail
rmdir /s /q build dist 2>nul
del /q MetaLock.spec 2>nul
echo.
echo Готово: MetaLock.exe лежит в этой папке. Его и отправляй другим.
pause
exit /b 0
:fail
echo.
echo Сборка не удалась. Скопируй текст выше и пришли его.
pause
exit /b 1
