@echo off
rem Run the T2 e2e and capture output to a file (for remote/scheduled runs).
rem Place anywhere under the repo snapshot; %~dp0.. = snapshot root.
cd /d "%~dp0.."
python -u scripts\e2e_io_windows.py > e2e_out.txt 2>&1
echo EXIT=%errorlevel% >> e2e_out.txt
