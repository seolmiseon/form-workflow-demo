# Run once in the user's ordinary PowerShell, not inside an agent execution silo.
$ErrorActionPreference = 'Stop'
$taskName = 'CodexJobApplicationCollector'
$root = $PSScriptRoot
$python = 'C:/Users/EXAMPLE/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe'
$script = Join-Path $root 'collector_supervisor.py'
$cli = (Get-Command codex -ErrorAction Stop).Source
@{ executable = $cli } | ConvertTo-Json | Set-Content -Encoding utf8 (Join-Path $root 'state/cli-runtime.json')
if (-not (Test-Path -LiteralPath $python) -or -not (Test-Path -LiteralPath $script)) { throw 'Runtime missing' }
$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing -and ($existing.Actions.Execute -ne $python -or $existing.Actions.Arguments -ne ('"' + $script + '"'))) {
    throw 'Task name already belongs to another command; refusing overwrite'
}
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $python -Argument ('"' + $script + '"') -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Get-ScheduledTaskInfo -TaskName $taskName | Format-List LastRunTime,LastTaskResult,NextRunTime
Write-Host 'Installed. Evidence is runtime/state/supervisor-status.json. Installation is not a verified application result.'
