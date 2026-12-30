$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
& $python -u (Join-Path $PSScriptRoot 'verify.py')
exit $LASTEXITCODE
