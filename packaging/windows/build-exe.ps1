# Build the Windows onedir bundle + setup.exe. RUN ON WINDOWS ONLY.
# Prereqs: Python 3.12 x64 on PATH (py -3.12), Inno Setup 6 (iscc).
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..\..")

py -3.12 -m venv .venv-build
.\.venv-build\Scripts\python -m pip install --upgrade pip
.\.venv-build\Scripts\pip install -e ".[app,perception,io,pointer,mcp,tls]" "pyinstaller>=6,<7"
.\.venv-build\Scripts\pyinstaller packaging\windows\host.spec --noconfirm
.\.venv-build\Scripts\pyinstaller packaging\windows\bridge.spec --noconfirm

iscc packaging\windows\windows.iss
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }

Get-ChildItem dist\3monkey-vision-setup-*.exe | ForEach-Object {
    (Get-FileHash $_.FullName -Algorithm SHA256).Hash + "  " + $_.Name
} | Set-Content dist\windows_SHA256SUMS
Write-Host "OK: dist\3monkey-vision-setup-*.exe + windows_SHA256SUMS"