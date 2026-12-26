[CmdletBinding()]
param(
    [switch]$SkipFullTests
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$TempRoot = Join-Path $Root 'tmp'
$PyCacheRoot = Join-Path $TempRoot 'pycache'
New-Item -ItemType Directory -Path $PyCacheRoot -Force | Out-Null
$env:TEMP = $TempRoot
$env:TMP = $TempRoot
$env:TMPDIR = $TempRoot
$env:PYTHONPYCACHEPREFIX = $PyCacheRoot

$Python = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Project virtual-environment interpreter not found: $Python"
}

Write-Host 'ATLAS Phase G verification'
Write-Host "Project root: $Root"
Write-Host "Interpreter: $Python"

& $Python -c "import pydantic_settings, sys; print('Python:', sys.version.split()[0]); print('pydantic-settings:', pydantic_settings.__version__)"
if ($LASTEXITCODE -ne 0) { throw 'Virtual-environment dependency check failed.' }

if (-not $SkipFullTests) {
    Write-Host 'Running full repository test suite...'
    & $Python -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw "Full test suite failed with exit code $LASTEXITCODE." }
} else {
    Write-Host 'Full repository test suite skipped by request.'
}

Write-Host 'Validating knowledge registry...'
& $Python -m app.knowledge.validation --json
if ($LASTEXITCODE -ne 0) { throw 'Knowledge registry validation failed.' }

Write-Host 'Running retrieval benchmark...'
& $Python -c "from app.knowledge.evaluation import run_retrieval_benchmark; import json; report = run_retrieval_benchmark(); print(json.dumps(report.to_dict(), indent=2)); raise SystemExit(0 if report.passed else 1)"
if ($LASTEXITCODE -ne 0) { throw 'Retrieval benchmark failed.' }

Write-Host 'Auditing source freshness...'
$AsOf = Get-Date -Format 'yyyy-MM-dd'
& $Python scripts\audit_knowledge_sources.py --as-of $AsOf
if ($LASTEXITCODE -ne 0) { throw 'Source freshness audit failed.' }

Write-Host 'Auditing claim-to-source support ledger...'
& $Python scripts\audit_claim_support.py --json
if ($LASTEXITCODE -ne 0) { throw 'Claim-support review ledger validation failed.' }

Write-Host 'Building integrated offline Phase G health report...'
& $Python scripts\build_phase_g_health_report.py --as-of $AsOf
if ($LASTEXITCODE -ne 0) { throw 'Integrated Phase G health report failed.' }

Write-Host 'Compiling Python modules...'
& $Python -m compileall -q app tests scripts
if ($LASTEXITCODE -ne 0) { throw 'Python compileall failed.' }

Write-Host 'Checking Git whitespace errors...'
git diff --check
if ($LASTEXITCODE -ne 0) { throw 'git diff --check failed.' }

Write-Host 'PHASE_G_VERIFICATION_OK'
