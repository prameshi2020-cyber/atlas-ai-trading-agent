$ErrorActionPreference = 'Stop'
$root = 'E:\ATLAS'
& (Join-Path $root 'run_python.ps1') -PythonArgs @('-c', "import app.dashboard_server as s; raise SystemExit(s.main(['--port', '8765']))")
exit $LASTEXITCODE
