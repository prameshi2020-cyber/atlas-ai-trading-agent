<#
.SYNOPSIS
    Offline, advisory-only daily trend ATR report runner for the core 3-asset basket
    (BTCUSDT, ETHUSDT, PAXGUSDT). Never places orders or touches data\atlas.db.

.PARAMETER UpdateData
    Optional switch. When provided, updates the core-3 daily research CSVs from
    public data.binance.vision archives before generating the advisory report.
#>
[CmdletBinding()]
param(
    [switch]$UpdateData
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -Path $repoRoot

$pythonExe = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "Project venv Python not found: $pythonExe"
}

$dbPath = Join-Path $repoRoot "data\atlas.db"
$dbHashBefore = if (Test-Path -LiteralPath $dbPath) { (Get-FileHash -Path $dbPath -Algorithm SHA256).Hash } else { $null }

if ($UpdateData) {
    $updaterScript = Join-Path $repoRoot "scripts\update_daily_research_csv.py"
    if (-not (Test-Path -LiteralPath $updaterScript)) {
        throw "CSV updater script not found: $updaterScript"
    }
    Write-Host "=== Updating Core-3 Daily Research CSVs (-UpdateData) ===" -ForegroundColor Cyan
    & $pythonExe $updaterScript | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "CSV update failed (exit $LASTEXITCODE); aborting advisory report (fail-closed)."
    }
}

$outDir = Join-Path $repoRoot "reports\daily_trend_advisory"
New-Item -ItemType Directory -Path $outDir -Force | Out-Null

$stamp = (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd")
$mdDated = Join-Path $outDir "${stamp}_core3.md"
$jsonDated = Join-Path $outDir "${stamp}_core3.json"
$mdLatest = Join-Path $outDir "latest_core3.md"
$jsonLatest = Join-Path $outDir "latest_core3.json"

$commonArgs = @(
    "-m", "app.analysis.daily_trend_atr",
    "--asset", "BTCUSDT:data/research_ohlcv_ext/BTCUSDT_1d_6y.csv",
    "--asset", "ETHUSDT:data/research_ohlcv_ext/ETHUSDT_1d_6y.csv",
    "--asset", "PAXGUSDT:data/research_ohlcv_ext/PAXGUSDT_1d_6y.csv",
    "--start-idx", "205",
    "--target-ann-vol", "0.20",
    "--min-rebalance-delta", "0.05"
)

& $pythonExe @commonArgs --format markdown --output $mdDated | Out-Host
if ($LASTEXITCODE -ne 0) { throw "Markdown report generation failed (exit $LASTEXITCODE)" }

& $pythonExe @commonArgs --format json --output $jsonDated | Out-Null
if ($LASTEXITCODE -ne 0) { throw "JSON report generation failed (exit $LASTEXITCODE)" }

Copy-Item -LiteralPath $mdDated -Destination $mdLatest -Force
Copy-Item -LiteralPath $jsonDated -Destination $jsonLatest -Force

if ($null -ne $dbHashBefore) {
    $dbHashAfter = (Get-FileHash -Path $dbPath -Algorithm SHA256).Hash
    if ($dbHashBefore -ne $dbHashAfter) {
        throw "SAFETY VIOLATION: data\atlas.db hash changed during offline advisory run!"
    }
}

Write-Host "`nSaved advisory reports:" -ForegroundColor Green
Write-Host "  - $mdDated"
Write-Host "  - $jsonDated"
Write-Host "  - $mdLatest"
Write-Host "  - $jsonLatest"