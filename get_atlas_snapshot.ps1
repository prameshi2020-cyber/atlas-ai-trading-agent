param(
    [string]$TargetTime = "",
    [switch]$Utc,
    [switch]$NoClipboard
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$projectRoot = "E:\ATLAS"
Set-Location -Path $projectRoot
$tempRoot = Join-Path $projectRoot "tmp"
$pyCacheRoot = Join-Path $tempRoot "pycache"
New-Item -ItemType Directory -Path $pyCacheRoot -Force | Out-Null
$env:TEMP = $tempRoot
$env:TMP = $tempRoot
$env:TMPDIR = $tempRoot
$env:PYTHONPYCACHEPREFIX = $pyCacheRoot

$pythonExe = Join-Path $projectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "Python executable not found: $pythonExe"
}

if (-not [string]::IsNullOrWhiteSpace($TargetTime)) {
    if ($TargetTime -notmatch '^([01]\d|2[0-3]):([0-5]\d)$') {
        throw "TargetTime must be HH:mm (e.g. 07:35 or 14:20)."
    }

    $parts = $TargetTime.Split(":")
    $now = if ($Utc) { [DateTime]::UtcNow } else { [DateTime]::Now }
    $target = [DateTime]::new($now.Year, $now.Month, $now.Day, [int]$parts[0], [int]$parts[1], 0, $now.Kind)

    if ($target -le $now) {
        $target = $target.AddDays(1)
    }

    while ($true) {
        $curr = if ($Utc) { [DateTime]::UtcNow } else { [DateTime]::Now }
        $remaining = $target - $curr
        if ($remaining.TotalSeconds -le 0) { break }

        $remStr = "{0:hh\:mm\:ss}" -f $remaining
        $tzLabel = if ($Utc) { "UTC" } else { "Local" }
        Write-Progress -Activity "Waiting for target snapshot time ($TargetTime $tzLabel)" `
                       -Status "Remaining: $remStr" `
                       -PercentComplete 0
        Start-Sleep -Seconds ([Math]::Min(15, [Math]::Ceiling($remaining.TotalSeconds)))
    }
    Write-Progress -Activity "Waiting for target snapshot time" -Completed
}

$capturedAtUtc = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")

$digestOut = & $pythonExe -m app.analysis.operator_digest --db data/atlas.db --timeframe 5m 2>&1
$stopOut   = & $pythonExe -m app.analysis.stop_efficiency --db data/atlas.db --timeframe 5m 2>&1
$tfOut     = & $pythonExe -m app.analysis.timeframe_comparison --db data/atlas.db 2>&1

$bundle = @"
=== ATLAS COMBINED READ-ONLY REPORT ===
Captured At (UTC): $capturedAtUtc
Database: data/atlas.db (mode=ro)

--- [1/3] OPERATOR DIGEST (5m) ---
$($digestOut -join "`n")

--- [2/3] STOP EFFICIENCY (5m) ---
$($stopOut -join "`n")

--- [3/3] TIMEFRAME COMPARISON ---
$($tfOut -join "`n")
"@

Write-Output $bundle

if (-not $NoClipboard) {
    try {
        Set-Clipboard -Value $bundle
        Write-Host "`n[OK] Copied full report to clipboard." -ForegroundColor Green
    } catch {
        Write-Warning "Could not copy to clipboard automatically."
    }
}
