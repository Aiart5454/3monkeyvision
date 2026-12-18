@echo off
rem Windows build+verify chain for 3monkey_vision (P1). ASCII only.
cd /d %USERPROFILE%\3mv\p1
set PY=%USERPROFILE%\3mv\.venv\Scripts\python.exe
set ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe

echo === REBUILD ===
%PY% -m PyInstaller packaging\windows\host.spec --noconfirm > pyi.log 2>&1
findstr /i /c:"ERROR" /c:"completed successfully" pyi.log
if not exist dist\3monkey_vision\3monkey_vision.exe (echo BUNDLE_MISSING & exit /b 1)

echo === BRIDGE ===
%PY% -m PyInstaller packaging\windows\bridge.spec --noconfirm > pyi_bridge.log 2>&1
findstr /i /c:"ERROR" /c:"completed successfully" pyi_bridge.log
if not exist dist\3monkey_mcp_bridge\3monkey_mcp_bridge.exe (echo BRIDGE_MISSING & exit /b 1)

echo === SMOKE ===
del smoke_out.txt stop.txt 2>nul
start "" /b cmd /c "dist\3monkey_vision\3monkey_vision.exe --mock --port 0 --stop-file stop.txt > smoke_out.txt 2>&1"
ping -n 9 127.0.0.1 >nul
echo. > stop.txt
ping -n 8 127.0.0.1 >nul
type smoke_out.txt
for /f %%i in ('tasklist /fi "imagename eq 3monkey_vision.exe" /fo csv /nh ^| find /c "3monkey"') do set ALIVE=%%i
echo SMOKE_ALIVE=%ALIVE%
if not "%ALIVE%"=="0" (echo SMOKE_STILL_RUNNING ^& exit /b 1)

echo === BRIDGE SMOKE ===
rem no THREEMONKEY_URL in env: the bridge must exit with a clear guidance line
dist\3monkey_mcp_bridge\3monkey_mcp_bridge.exe > bridge_smoke.txt 2>&1
type bridge_smoke.txt
findstr /c:"THREEMONKEY_URL" bridge_smoke.txt >nul || (echo BRIDGE_SMOKE_FAIL & exit /b 1)

echo === ISCC ===
if not exist "%ISCC%" (echo ISCC_NOT_FOUND & exit /b 1)
"%ISCC%" packaging\windows\windows.iss > iscc.log 2>&1
findstr /i /c:"Successful" /c:"Error" iscc.log
if not exist dist\3monkey_vision-win-x64-setup.exe (echo SETUP_MISSING & exit /b 1)

echo === HASH ===
certutil -hashfile dist\3monkey_vision-win-x64-setup.exe SHA256 | findstr /v /i "hash"
echo CHAIN_DONE