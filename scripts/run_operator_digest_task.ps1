# ATLAS hourly operator digest scheduled-task entry point.
# Keeps Python temp files and bytecode caches on the project drive.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Root = 'E:\ATLAS'
Set-Location -Path $Root

$TempRoot = Join-Path $Root 'tmp'
$PyCacheRoot = Join-Path $TempRoot 'pycache'
New-Item -ItemType Directory -Path $PyCacheRoot -Force | Out-Null
$env:TEMP = $TempRoot
$env:TMP = $TempRoot
$env:TMPDIR = $TempRoot
$env:PYTHONPYCACHEPREFIX = $PyCacheRoot

$Python = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "ATLAS virtual-environment Python not found: $Python"
}

$LogRoot = Join-Path $Root 'logs'
New-Item -ItemType Directory -Path $LogRoot -Force | Out-Null
$OutputPath = Join-Path $LogRoot ("operator_digest_{0}.md" -f (Get-Date -Format 'yyyyMMdd_HHmmss'))

$Digest = & $Python -m app.analysis.operator_digest --db data/atlas.db --timeframe 5m --since "2026-12-20T19:30:00+00:00"
if ($LASTEXITCODE -ne 0) {
    throw "Operator digest generation failed with exit code $LASTEXITCODE."
}
$Digest | Set-Content -LiteralPath $OutputPath -Encoding UTF8

$Cutoff = (Get-Date).AddDays(-7)
Get-ChildItem -LiteralPath $LogRoot -Filter 'operator_digest_*.md' -File -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt $Cutoff } |
    Remove-Item -Force -ErrorAction SilentlyContinue
