@echo off
rem Silent install/uninstall verification for 3monkey_vision setup.exe.
cd /d %USERPROFILE%\3mv\p1
set APPDIR=%LOCALAPPDATA%\Programs\3monkey_vision

echo === SIZE ===
dir dist\3monkey_vision-win-x64-setup.exe | findstr /i "3monkey"

echo === INSTALL ===
dist\3monkey_vision-win-x64-setup.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-
ping -n 6 127.0.0.1 >nul
if exist "%APPDIR%\3monkey_vision.exe" (echo INSTALL_OK) else (echo INSTALL_FAIL & exit /b 1)

echo === RUN_INSTALLED ===
del stop2.txt 2>nul
start "" /b cmd /c "cd /d %USERPROFILE%\3mv\p1 && ""%APPDIR%\3monkey_vision.exe"" --mock --port 0 --stop-file stop2.txt > smoke2.txt 2>&1"
ping -n 9 127.0.0.1 >nul
echo. > stop2.txt
ping -n 8 127.0.0.1 >nul
findstr /i /c:"pairing" /c:"transport" smoke2.txt
tasklist /fi "imagename eq 3monkey_vision.exe" /fo csv /nh | find /c "3monkey"

echo === UNINSTALL ===
if exist "%APPDIR%\unins000.exe" ("%APPDIR%\unins000.exe" /VERYSILENT /SUPPRESSMSGBOXES) else (echo NO_UNINS & exit /b 1)
ping -n 8 127.0.0.1 >nul
if exist "%APPDIR%\3monkey_vision.exe" (echo UNINSTALL_FAIL & exit /b 1) else (echo UNINSTALL_OK)
echo INSTALLTEST_DONE