$ErrorActionPreference = 'Stop'
$root = 'E:\ATLAS'
$python = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw "Base Python not found: $python" }

$bootstrap = "import os,sys; root=r'E:\ATLAS'; temp=root+r'\tmp'; os.makedirs(temp,exist_ok=True); os.makedirs(temp+r'\pycache',exist_ok=True); os.environ['TEMP']=temp; os.environ['TMP']=temp; os.environ['TMPDIR']=temp; sys.pycache_prefix=temp+r'\pycache'; sys.path.insert(0,root+r'\.venv\Lib\site-packages'); sys.path.insert(0,root); "
$feedCode = $bootstrap + "from app.market.feed_service import main; main()"
$dashboardCode = $bootstrap + "import app.dashboard_server as s; raise SystemExit(s.main(['--port','8765']))"
$user = "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$definitions = @(
    @{ Name = 'ATLAS-Market-Data-Feed'; Code = $feedCode; Description = 'Public-only OHLCV and derivatives research feed. No trading execution.' },
    @{ Name = 'ATLAS-Dashboard'; Code = $dashboardCode; Description = 'Localhost-only read-only ATLAS dashboard.' }
)
foreach ($item in $definitions) {
    $arguments = '-c "' + $item.Code + '"'
    $action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $root
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $item.Name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description $item.Description -Force | Out-Null
    $task = Get-ScheduledTask -TaskName $item.Name
    [pscustomobject]@{ Task = $item.Name; State = $task.State; Execute = $task.Actions.Execute; Arguments = $task.Actions.Arguments }
}
