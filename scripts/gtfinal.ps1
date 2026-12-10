<#
GroundTruth final stack, one command.   Double-click GroundTruth.cmd, or:

  .\scripts\gtfinal.ps1 [up|down|status|logs|reset]

  up     (default) build the images if needed, start everything, wait until it answers, open the browser
  down   stop the stack (data kept)
  status show the containers
  logs   follow the logs
  reset  stop and DELETE this stack's database and volumes (asks first)

Web http://localhost:3000   API http://localhost:8000/docs
Demo credentials: .demo-secrets\final\demo-passwords.tsv (written on first start, never logged)
#>
param([ValidateSet('up', 'down', 'status', 'logs', 'reset')][string]$Action = 'up')
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)

$compose = @('compose', '-p', 'gtfinal', '-f', 'docker-compose.yml', '-f', 'docker-compose.final.yml')
$webUrl = 'http://localhost:3000'
$apiUrl = 'http://localhost:8000'
$credFile = '.demo-secrets\final\demo-passwords.tsv'

function Invoke-Compose {
  param([string[]]$Rest)
  # Docker writes progress to stderr; Windows PowerShell 5.1 would turn that into an error under 'Stop'.
  $ErrorActionPreference = 'Continue'
  & docker @compose @Rest 2>&1 | ForEach-Object { "$_" }
  if ($LASTEXITCODE -ne 0) { throw "docker compose $($Rest -join ' ') failed ($LASTEXITCODE)" }
}

$ErrorActionPreference = 'Continue'
docker info --format '{{.ServerVersion}}' *> $null
$ErrorActionPreference = 'Stop'
if ($LASTEXITCODE -ne 0) { throw 'Docker is not running. Start Docker Desktop, then run this again.' }

switch ($Action) {
  'down' { Invoke-Compose @('down'); return }
  'status' { Invoke-Compose @('ps', '-a'); return }
  'logs' { Invoke-Compose @('logs', '-f', '--tail', '100'); return }
  'reset' {
    $ok = Read-Host 'This deletes the gtfinal database, uploads and ingested data. Type RESET to continue'
    if ($ok -ne 'RESET') { Write-Host 'Cancelled.'; return }
    Invoke-Compose @('down', '-v')
    if (Test-Path $credFile) { Remove-Item $credFile }
    Write-Host 'Stack and its volumes removed.'
    return
  }
}

foreach ($port in 3000, 8000) {
  $busy = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue
  $ErrorActionPreference = 'Continue'
  $ours = docker @compose ps -q 2>$null
  $ErrorActionPreference = 'Stop'
  if ($busy -and -not $ours) { throw "Port $port is already in use by another program. Stop it, then run this again." }
}

if (-not (Test-Path .env)) { Copy-Item .env.example .env; Write-Host 'Created .env from .env.example' }
New-Item -ItemType Directory -Force '.demo-secrets\final' | Out-Null

Write-Host 'Building and starting GroundTruth (the first build takes several minutes)...'
Invoke-Compose @('up', '-d', '--build')

Write-Host -NoNewline 'Waiting for the app to answer'
$deadline = (Get-Date).AddMinutes(5)
$ready = $false
while ((Get-Date) -lt $deadline) {
  try {
    $api = Invoke-WebRequest "$apiUrl/health" -UseBasicParsing -TimeoutSec 5
    $web = Invoke-WebRequest "$webUrl/login" -UseBasicParsing -TimeoutSec 5
    if ($api.StatusCode -eq 200 -and $web.StatusCode -eq 200) { $ready = $true; break }
  } catch { }
  Write-Host -NoNewline '.'
  Start-Sleep -Seconds 3
}
Write-Host ''
if (-not $ready) { Invoke-Compose @('ps', '-a'); throw "The app did not answer within 5 minutes. See: .\scripts\gtfinal.ps1 logs" }

Write-Host ''
Write-Host 'GroundTruth is running.'
Write-Host "  Web app     $webUrl"
Write-Host "  API docs    $apiUrl/docs"
if (Test-Path $credFile) { Write-Host "  Demo logins $((Resolve-Path $credFile).Path)" }
Write-Host '  Stop with   .\scripts\gtfinal.ps1 down'
Start-Process "$webUrl/login"
