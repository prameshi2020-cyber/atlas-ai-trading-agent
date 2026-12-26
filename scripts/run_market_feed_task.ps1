$ErrorActionPreference = 'Stop'
$root = 'E:\ATLAS'
& (Join-Path $root 'run_python.ps1') -PythonArgs @('-c', 'from app.market.feed_service import main; main()')
exit $LASTEXITCODE
