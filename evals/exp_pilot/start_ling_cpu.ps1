param(
  [string]$Model = "C:\Users\Ferro\Desktop\Agent_test\Ling-3.0-tiny-q4_k_m.gguf",
  [string]$Server = "C:\Users\Ferro\Desktop\Agent_test\llama.cpp\llama-server.exe",
  [int]$Context = 12288,
  [int]$Threads = 4
)

$ErrorActionPreference = "Stop"
$Pilot = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogDir = Join-Path $Pilot "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$PidFile = Join-Path $LogDir "llama-server.pid"
$OutLog = Join-Path $LogDir "llama-server.out.log"
$ErrLog = Join-Path $LogDir "llama-server.err.log"

if (-not (Test-Path $Server)) { throw "llama-server not found: $Server" }
if (-not (Test-Path $Model)) { throw "model not found: $Model" }

$existing = Get-Process llama-server -ErrorAction SilentlyContinue
if ($existing) {
  Write-Host "llama-server is already running (PID $($existing.Id)); not starting another."
  exit 0
}

Remove-Item $PidFile, $OutLog, $ErrLog -Force -ErrorAction SilentlyContinue
$process = Start-Process -FilePath $Server -ArgumentList @(
  "-m", $Model,
  "--host", "127.0.0.1",
  "--port", "8080",
  "-c", "$Context",
  "--parallel", "1",
  "-t", "$Threads",
  "--device", "none",
  "-ngl", "0",
  "--jinja"
) -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog -PassThru -WindowStyle Hidden

$process.Id | Set-Content $PidFile
Write-Host "starting CPU-only Ling: PID $($process.Id), context=$Context, threads=$Threads"

for ($i = 0; $i -lt 90; $i++) {
  Start-Sleep -Seconds 2
  try {
    $response = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:8080/v1/models" -TimeoutSec 3
    if ($response.StatusCode -eq 200) {
      Write-Host "Ling ready at http://127.0.0.1:8080/v1 (CPU only, no GPU offload)"
      exit 0
    }
  } catch {
    # still loading
  }
}

Write-Host "server did not become ready; last log lines:"
Get-Content $ErrLog -Tail 20 -ErrorAction SilentlyContinue
Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
exit 1
