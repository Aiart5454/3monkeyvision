$ErrorActionPreference = 'Stop'
$root = 'C:\Users\12C2~1\3mv'
$bat = Join-Path $root 'scripts\e2e_run_windows.bat'
$out = Join-Path $root 'e2e_out.txt'
Remove-Item $out -ErrorAction SilentlyContinue
$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$bat`""
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive
Register-ScheduledTask -TaskName '3mv_e2e' -Action $action -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName '3mv_e2e'
Write-Output 'TASK_STARTED'