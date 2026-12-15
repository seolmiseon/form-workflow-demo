param([int]$StartupTimeoutSeconds = 20, [int]$MaxStatusAgeSeconds = 15)
$ErrorActionPreference = 'Stop'
# Never launch a detached child from the agent shell: it may die with that shell.
$task = Get-ScheduledTask -TaskName 'CodexJobApplicationCollector' -ErrorAction Stop
$expected = Join-Path $PSScriptRoot 'collector_supervisor.py'
if ($task.Actions.Arguments -ne ('"' + $expected + '"')) { throw 'Unexpected scheduled task action' }
Start-ScheduledTask -TaskName $task.TaskName
$deadline = (Get-Date).AddSeconds($StartupTimeoutSeconds)
do {
    $path = Join-Path $PSScriptRoot 'state/peer-collector-status.json'
    if (Test-Path -LiteralPath $path) {
        $s = Get-Content -Raw -LiteralPath $path | ConvertFrom-Json
        $age = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000 - $s.updated
        if ($s.state -eq 'running' -and $age -ge 0 -and $age -lt $MaxStatusAgeSeconds) {
            $mismatch = $false
            foreach ($prop in $s.runtimeHashes.PSObject.Properties) {
                if ((Get-FileHash -LiteralPath (Join-Path $PSScriptRoot $prop.Name) -Algorithm SHA256).Hash.ToLower() -ne $prop.Value) { $mismatch = $true }
            }
            if ($mismatch) { throw 'Collector uses stale code; request managed restart before proceeding' }
            $s | ConvertTo-Json -Depth 8 -Compress
            return
        }
    }
    Start-Sleep -Milliseconds 500
} while ((Get-Date) -lt $deadline)
throw 'No fresh collector heartbeat. Check scheduled task and supervisor logs. Do not report readiness.'
