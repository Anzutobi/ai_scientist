$ErrorActionPreference = "SilentlyContinue"
$Pilot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PidFile = Join-Path $Pilot "logs\llama-server.pid"

if (Test-Path $PidFile) {
  $pidValue = (Get-Content $PidFile -Raw).Trim()
  if ($pidValue) {
    $process = Get-Process -Id ([int]$pidValue) -ErrorAction SilentlyContinue
    if ($process) {
      Stop-Process -Id $process.Id -Force
      Write-Host "stopped llama-server PID $($process.Id)"
    }
  }
  Remove-Item $PidFile -Force
} else {
  Get-Process llama-server -ErrorAction SilentlyContinue | ForEach-Object {
    Stop-Process -Id $_.Id -Force
    Write-Host "stopped llama-server PID $($_.Id)"
  }
}
