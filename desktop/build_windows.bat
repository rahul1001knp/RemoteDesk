@echo off
REM Builds RemoteDeskHost.exe and RemoteDesk.exe into the "dist" folder.
REM Needs Python 3.10+ from python.org (tick "Add python.exe to PATH" when installing).
cd /d "%~dp0"
python -m venv .venv || goto :error
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements-host.txt pyinstaller || goto :error
python make_icon.py || goto :error

pyinstaller --noconfirm --onefile --noconsole --name RemoteDeskHost --icon remotedesk.ico ^
  --hidden-import pystray._win32 host_app.py || goto :error
pyinstaller --noconfirm --onefile --noconsole --name RemoteDesk --icon remotedesk.ico ^
  client_app.py || goto :error

echo.
echo Done!  Your apps are in: %~dp0dist
echo   RemoteDeskHost.exe  - install on the laptop you want to control
echo   RemoteDesk.exe      - install on the PC you connect from
pause
exit /b 0

:error
echo Build failed - see the messages above.
pause
exit /b 1
