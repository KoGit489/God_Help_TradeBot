# Install for the signed-in user. No stored password and no elevation.
param([Parameter(Mandatory=$true)][string]$Destination)
$ErrorActionPreference = "Stop"
if ($Destination -notmatch '^[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9.-]+$') {throw 'Invalid SSH host'}
$directory = Join-Path $env:LOCALAPPDATA 'GodHelpTradeBot'
$watcher = Join-Path $directory 'watch-paper.py'
$name = 'God Help TradeBot - off-host health'
$python = (& py -I -c "import sys;print(sys.executable)")
if ($LASTEXITCODE -ne 0) {throw 'Python unavailable'}
$executable = Join-Path (Split-Path $python) 'pythonw.exe'
if (-not (Test-Path -LiteralPath $executable)) {throw 'Missing windowless Python'}
$existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($existing -and $existing.Description -ne 'Read-only God Help TradeBot observer') {throw 'Unrelated task with this name'}
New-Item -ItemType Directory -Path $directory -Force | Out-Null
if ((Get-Item -LiteralPath $directory).Attributes -band [IO.FileAttributes]::ReparsePoint) {throw 'Unsafe watcher directory'}
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'watch-paper.py') -Destination $watcher -Force
$action = New-ScheduledTaskAction -Execute $executable -Argument ('-IB "' + $watcher + '" ' + $Destination)
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Description 'Read-only God Help TradeBot observer' -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName $name
Get-ScheduledTask -TaskName $name | Select-Object TaskName,State
