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
$tempRoot = Join-Path $repoRoot 'tmp'
$pyCacheRoot = Join-Path $tempRoot 'pycache'
New-Item -ItemType Directory -Path $pyCacheRoot -Force | Out-Null
$env:TEMP = $tempRoot
$env:TMP = $tempRoot
$env:TMPDIR = $tempRoot
$env:PYTHONPYCACHEPREFIX = $pyCacheRoot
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

# --- Optional Non-Blocking Core-3 Correlation & Trigger Radar ---
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$radarScript = Join-Path $repoRoot "scripts\run_core3_correlation_radar.py"
$radarSrcDir = Join-Path $repoRoot "data\research_ohlcv_ext"
$radarStageDir = Join-Path $repoRoot "tmp\core3_radar_stage"
$radarOutDir = Join-Path $repoRoot "reports\core3_correlation_radar"
$radarAdvisoryJson = if (Get-Variable -Name "jsonLatest" -ErrorAction SilentlyContinue) { $jsonLatest } else { Join-Path $repoRoot "reports\daily_trend_advisory\latest_core3.json" }
$radarPython = if (Get-Variable -Name "pythonExe" -ErrorAction SilentlyContinue) { $pythonExe } else { Join-Path $repoRoot ".venv\Scripts\python.exe" }

if (Test-Path -LiteralPath $radarScript) {
    try {
        if (Test-Path -LiteralPath $radarStageDir) {
            Remove-Item -LiteralPath $radarStageDir -Recurse -Force
        }
        New-Item -ItemType Directory -Path $radarStageDir -Force | Out-Null

        $radarMap = @{
            "BTCUSDT_1d.csv"  = Join-Path $radarSrcDir "BTCUSDT_1d_6y.csv"
            "ETHUSDT_1d.csv"  = Join-Path $radarSrcDir "ETHUSDT_1d_6y.csv"
            "PAXGUSDT_1d.csv" = Join-Path $radarSrcDir "PAXGUSDT_1d_6y.csv"
        }

        foreach ($entry in $radarMap.GetEnumerator()) {
            if (-not (Test-Path -LiteralPath $entry.Value)) {
                throw "Missing source CSV: $($entry.Value)"
            }
            $dst = Join-Path $radarStageDir $entry.Key
            New-Item -ItemType HardLink -Path $dst -Target $entry.Value | Out-Null
        }

        & $radarPython $radarScript `
            --data-dir $radarStageDir `
            --advisory-json $radarAdvisoryJson `
            --output-dir $radarOutDir

        if ($LASTEXITCODE -ne 0) {
            Write-Warning "[RADAR_NON_BLOCKING] exited with code $LASTEXITCODE; keeping primary advisory intact."
        }
    }
    catch {
        Write-Warning "[RADAR_NON_BLOCKING] failed: $($_.Exception.Message)"
    }
    finally {
        if (Test-Path -LiteralPath $radarStageDir) {
            Remove-Item -LiteralPath $radarStageDir -Recurse -Force
        }
    }
}

Write-Host "`nSaved advisory reports:" -ForegroundColor Green
Write-Host "  - $mdDated"
Write-Host "  - $jsonDated"
Write-Host "  - $mdLatest"
Write-Host "  - $jsonLatest"
