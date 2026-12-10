@echo off
chcp 65001 >nul
echo Ставлю пакет pywebview, чтобы приложение открывалось в своём окне, а не в браузере.
python -m pip install pywebview
echo.
echo Готово. Теперь запускай "Запуск.bat".
pause
