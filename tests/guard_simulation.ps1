param([string]$TempRoot)
. (Join-Path $PSScriptRoot '..\keepalive.ps1')
$data=$TempRoot
$python=$PSHOME
$logFile=Join-Path $data 'test.log'
$script:step=0
$script:starts=0
$script:stops=0
$script:live=$false
$script:born=Get-Date
$FailureLimit=2
function Get-Process {
    param($Name,$Id,$ErrorAction)
    if ($Name -and $script:step -eq 0) { return }
    $fake=[pscustomobject]@{SessionId=1;StartTime=$script:born}
    $fake | Add-Member ScriptMethod WaitForExit { param($ms) return $true }
    return $fake
}
function Get-CimInstance {
    param($Filter,$OperationTimeoutSec)
    [pscustomobject]@{ProcessId=99;SessionId=1;CommandLine='python.exe "other\app.py"'}
    if ($script:live) {
        [pscustomobject]@{ProcessId=42;SessionId=1;CommandLine=('pythonw.exe "'+$appFile+'"');CreationDate=$script:born}
    }
}
function Invoke-RestMethod {
    param($Uri,$TimeoutSec,$MaximumRedirection,[switch]$UseBasicParsing)
    return @{healthy=($script:step -eq 2);pid=42}
}
function Start-AssistantServer { $script:starts++; $script:live=$true }
function Stop-Process {
    param($InputObject,[switch]$Force)
    $script:stops++
    $script:live=$false
}
function Start-Sleep {
    param($Seconds)
    if ($script:step -eq 0 -and $script:starts) { throw 'Started without WeChat' }
    if ($script:step -eq 3 -and $script:stops) { throw 'Early termination' }
    $script:step++
    Set-Variable -Scope 1 -Name nextStart -Value ([datetime]::MinValue)
    if ($script:step -eq 5) { throw 'done' }
}
try { Invoke-Guard } catch { if ($_.Exception.Message -ne 'done') { throw } }
if ($script:starts -ne 2 -or $script:stops -ne 1) { throw 'Recovery failed' }
[IO.File]::WriteAllText($logFile,('x' * 1MB))
Write-GuardLog 'rotation'
if (!(Test-Path -LiteralPath "$logFile.1")) { throw 'Rotation failed' }
'GUARD_OK'
