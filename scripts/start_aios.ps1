<#
.SYNOPSIS
  Repeatable Windows startup script for AI-OS V2 (Gateway + optional Agent Services).
.EXAMPLE
  .\scripts\start_aios.ps1
  .\scripts\start_aios.ps1 -WithAgents
#>
param(
    [switch]$WithAgents,
    [int]$GatewayPort = 8000
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$LogsDir = Join-Path $RepoRoot "workspace\logs"
New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null

if (-not (Test-Path (Join-Path $RepoRoot ".env"))) {
    Write-Warning ".env not found; copy .env.example to .env and set strong AI_OS_API_KEY and AI_OS_INTERNAL_TOKEN."
}

$pids = @{}

function Start-ManagedService {
    param([string]$Name, [string]$WorkDir, [int]$Port)
    $outLog = Join-Path $LogsDir "$Name.stdout.log"
    $errLog = Join-Path $LogsDir "$Name.stderr.log"
    $proc = Start-Process -FilePath "python" `
        -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "$Port") `
        -WorkingDirectory $WorkDir `
        -RedirectStandardOutput $outLog `
        -RedirectStandardError $errLog `
        -PassThru
    $pids[$Name] = @{ pid = $proc.Id; port = $Port; log = $outLog }
    Write-Host "[START] $Name (PID=$($proc.Id)) on http://127.0.0.1:$Port"
}

Start-ManagedService -Name "gateway" -WorkDir (Join-Path $RepoRoot "gateway") -Port $GatewayPort

if ($WithAgents) {
    Start-ManagedService -Name "open_interpreter" -WorkDir (Join-Path $RepoRoot "services\open-interpreter") -Port 8101
    Start-ManagedService -Name "browser_use"      -WorkDir (Join-Path $RepoRoot "services\browser-use")      -Port 8102
    Start-ManagedService -Name "openhands"        -WorkDir (Join-Path $RepoRoot "services\openhands")        -Port 8103
    Start-ManagedService -Name "crewai"           -WorkDir (Join-Path $RepoRoot "services\crewai")           -Port 8104
    Start-ManagedService -Name "autogpt"          -WorkDir (Join-Path $RepoRoot "services\autogpt")          -Port 8105
}

$pidFile = Join-Path $LogsDir "aios_pids.json"
$pids | ConvertTo-Json -Depth 4 | Set-Content -Path $pidFile -Encoding UTF8

# Wait for Gateway health check
$ready = $false
for ($i = 0; $i -lt 15; $i++) {
    Start-Sleep -Seconds 1
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$GatewayPort/ready" -TimeoutSec 2
        if ($resp.ready) {
            $ready = $true
            Write-Host "[OK] Gateway ready (DB schema v$($resp.database.schema_version), Ollama connected=$($resp.ollama.connected))"
            Write-Host "[UI] Open http://127.0.0.1:$GatewayPort/ui"
            break
        }
    } catch {}
}

if (-not $ready) {
    Write-Error "Gateway failed readiness check on port $GatewayPort. Inspect $LogsDir\gateway.stderr.log"
    exit 1
}
