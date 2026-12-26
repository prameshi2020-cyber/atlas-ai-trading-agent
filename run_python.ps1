param(
    [Parameter(Mandatory = $true)]
    [string[]]$PythonArgs
)
$ErrorActionPreference = 'Stop'
$ProjectRoot = $PSScriptRoot
$TempRoot = Join-Path $ProjectRoot 'tmp'
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python)) { throw "Project virtual-environment Python not found: $Python" }
New-Item -ItemType Directory -Path $TempRoot -Force | Out-Null
$PyCache = Join-Path $TempRoot 'pycache'
New-Item -ItemType Directory -Path $PyCache -Force | Out-Null
$env:TEMP = $TempRoot
$env:TMP = $TempRoot
$env:TMPDIR = $TempRoot
$env:PYTHONPYCACHEPREFIX = $PyCache
Push-Location $ProjectRoot
try {
    & $Python @PythonArgs
    exit $LASTEXITCODE
}
finally { Pop-Location }
