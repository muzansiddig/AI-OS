<#
.SYNOPSIS
  Clean shutdown script for AI-OS V2 managed processes started by start_aios.ps1.
#>
$ErrorActionPreference = "SilentlyContinue"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$pidFile = Join-Path $RepoRoot "workspace\logs\aios_pids.json"

if (-not (Test-Path $pidFile)) {
    Write-Host "[INFO] No running AI-OS PID file found at $pidFile."
    exit 0
}

$data = Get-Content $pidFile -Raw | ConvertFrom-Json
foreach ($prop in $data.PSObject.Properties) {
    $name = $prop.Name
    $procId = $prop.Value.pid
    if ($procId) {
        Stop-Process -Id $procId -Force
        Write-Host "[STOP] $name (PID=$procId)"
    }
}
Remove-Item -Path $pidFile -Force
Write-Host "[OK] AI-OS processes stopped."
