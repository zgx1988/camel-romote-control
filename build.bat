@echo off
chcp 65001 >nul
cd /d %~dp0
python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller --noconfirm --onefile --noconsole --name LanRemote main.py
echo.
echo 打包完成: dist\LanRemote.exe
pause
