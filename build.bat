@echo off
chcp 65001 >nul
cd /d %~dp0
python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller --noconfirm --onefile --noconsole --name IAT互联 main.py
echo.
echo 打包完成: dist\IAT互联.exe
pause
