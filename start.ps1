$ErrorActionPreference='Stop'
$projectDir=Split-Path -Parent $MyInvocation.MyCommand.Path
$cfgFile=Join-Path $projectDir 'private/config.json'
$useBgBridge=$false
if (Test-Path -LiteralPath $cfgFile) {
  try {
    $cfg=Get-Content -LiteralPath $cfgFile -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($cfg.transport -eq 'background_native') { $useBgBridge=$true }
  } catch {}
}
if ($useBgBridge) {
  Start-Process -FilePath (Join-Path $projectDir '.venv/Scripts/pythonw.exe') -ArgumentList ('"'+(Join-Path $projectDir 'start_background_wechat.py')+'"') -WorkingDirectory $projectDir -WindowStyle Hidden
}
$pidFile=Join-Path $projectDir 'private/server.pid'
$alreadyRunning=$false
if (Test-Path -LiteralPath $pidFile) {
  $savedPid=[int](Get-Content -LiteralPath $pidFile)
  $processInfo=Get-CimInstance Win32_Process -Filter "ProcessId=$savedPid"
  if ($processInfo -and $processInfo.CommandLine -like '*wechat-group-assistant*app.py*') { $alreadyRunning=$true }
}
if (!$alreadyRunning) {
  $server=Start-Process -FilePath (Join-Path $projectDir '.venv/Scripts/pythonw.exe') -ArgumentList ('"'+(Join-Path $projectDir 'app.py')+'"') -WorkingDirectory $projectDir -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $projectDir 'private/server.log') -RedirectStandardError (Join-Path $projectDir 'private/server-error.log')
  $server.Id | Set-Content -LiteralPath $pidFile
}
Start-Process 'http://127.0.0.1:8765'
