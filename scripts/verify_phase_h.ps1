param(
    [switch]$SkipFullTests
)

$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

$Python = Join-Path (Get-Location) '.venv\Scripts\python.exe'
if (-not (Test-Path $Python)) {
    throw "Canonical ATLAS virtual environment not found: $Python"
}

if (-not $SkipFullTests) {
    Write-Host 'Running full repository regression...'
    & $Python -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw 'Full repository regression failed.' }
}
else {
    Write-Host 'Running focused Phase H contract and architecture regressions...'
    & $Python -m pytest -q tests\test_research_evidence_quality.py tests\test_cross_asset_comparability.py tests\test_point_in_time_event_alignment.py tests\test_empirical_uncertainty.py tests\test_evidence_advisor_bridge.py tests\test_phase_h_unified_report.py tests\test_knowledge_architecture_boundary.py tests\test_knowledge_claim_support.py tests\test_phase_h_integration.py tests\test_dashboard_phase_h.py tests\test_phase_h_manifest_builder.py
    if ($LASTEXITCODE -ne 0) { throw 'Focused Phase H regression failed.' }
}

Write-Host 'Compiling application, tests, and scripts...'
& $Python -m compileall -q app tests scripts
if ($LASTEXITCODE -ne 0) { throw 'Python compileall failed.' }

Write-Host 'Running Phase G offline/static verification...'
& .\scripts\verify_phase_g.ps1 -SkipFullTests
if ($LASTEXITCODE -ne 0) { throw 'Phase G static verification failed.' }

Write-Host 'Checking whitespace and patch integrity...'
git diff --check
if ($LASTEXITCODE -ne 0) { throw 'git diff --check failed.' }

Write-Host 'PHASE_H_VERIFICATION_OK'
