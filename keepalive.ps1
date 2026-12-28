# Run in the interactive Windows session. Never launch or terminate WeChat.
param([ValidateRange(1,3600)][int]$IntervalSec=15,
      [ValidateRange(2,20)][int]$FailureLimit=4)
$ErrorActionPreference='Stop'
$root=$PSScriptRoot
$data=Join-Path $root 'private'
$python=Join-Path $root '.venv\Scripts\pythonw.exe'
$appFile=Join-Path $root 'app.py'
$pidFile=Join-Path $data 'server.pid'
$logFile=Join-Path $data 'keepalive.log'
$endpoint='http://127.0.0.1:8765/api/health'

function Write-GuardLog([string]$Message) {
    if ((Test-Path -LiteralPath $logFile) -and (Get-Item -LiteralPath $logFile).Length -ge 1MB) {
        Move-Item -LiteralPath $logFile -Destination "$logFile.1" -Force
    }
    Add-Content -LiteralPath $logFile -Encoding UTF8 -Value "$(Get-Date -Format s) $Message"
}

function Get-AssistantProcess {
    # A venv launcher and its Python child can both match. Only manage an
    # absolute app.py argument in this checkout, never a port owner by itself.
    $pattern='(?i)^\s*(?:"[^"]+"|\S+)\s+"?' + [regex]::Escape($appFile) + '"?\s*$'
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -OperationTimeoutSec 5 |
        Where-Object { $_.CommandLine -match $pattern -and $_.SessionId -eq (Get-Process -Id $PID).SessionId }
}

function Test-AssistantHealth($Processes) {
    try {
        $state=Invoke-RestMethod -Uri $endpoint -TimeoutSec 4 -MaximumRedirection 0 -UseBasicParsing
        return ($state.healthy -eq $true -and $Processes.ProcessId -contains [int]$state.pid)
    } catch { return $false }
}

function Start-AssistantServer {
    if (Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue) {
        Write-GuardLog 'Port busy, leaving unrelated listener alone'
        return
    }
    $server=Start-Process -FilePath $python -ArgumentList ('"'+$appFile+'"') -WorkingDirectory $root -WindowStyle Hidden -PassThru
    $server.Id | Set-Content -LiteralPath $pidFile
    Write-GuardLog "Started PID $($server.Id)"
}

function Invoke-Guard {
    if (!(Test-Path -LiteralPath $python)) { throw 'Run setup.ps1 first' }
    [void][IO.Directory]::CreateDirectory($data)
    $lock=[IO.File]::Open((Join-Path $data 'keepalive.lock'),'OpenOrCreate','ReadWrite','None')
    try {
        $failures=0
        $delay=15
        $nextStart=[datetime]::MinValue
        while ($true) {
            try {
                if (Get-Process -Name Weixin,WeChat -ErrorAction SilentlyContinue |
                        Where-Object SessionId -eq (Get-Process -Id $PID).SessionId) {
                    $servers=@(Get-AssistantProcess)
                    if ($servers.Count -and (Test-AssistantHealth $servers)) {
                        $failures=0
                        $delay=15
                    } elseif (!$servers.Count -or (++$failures -ge $FailureLimit)) {
                        if ([datetime]::UtcNow -ge $nextStart) {
                            $nextStart=[datetime]::UtcNow.AddSeconds($delay)
                            $delay=[Math]::Min(300, 2*$delay)
                            foreach ($server in $servers) {
                                $target=Get-Process -Id $server.ProcessId -ErrorAction SilentlyContinue
                                if ($target -and [Math]::Abs(($target.StartTime-$server.CreationDate).TotalSeconds) -lt 1) {
                                    Write-GuardLog "Unhealthy PID $($server.ProcessId), stopping"
                                    Stop-Process -InputObject $target -Force
                                    [void]$target.WaitForExit(5000)
                                }
                            }
                            if (!(Get-AssistantProcess)) { Start-AssistantServer }
                            $failures=0
                        }
                    }
                } else { $failures=0 }
            } catch {
                try { Write-GuardLog $_.Exception.GetType().Name } catch {}
            }
            Start-Sleep -Seconds $IntervalSec
        }
    } finally { $lock.Dispose() }
}

if ($MyInvocation.InvocationName -ne '.') { Invoke-Guard }
