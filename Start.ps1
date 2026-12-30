$ErrorActionPreference = 'Stop'
$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $venvPython)) { throw 'Run Setup.ps1 first.' }
$env:PYTHONIOENCODING = 'utf-8'
& $venvPython -u (Join-Path $PSScriptRoot 'server.py')
exit $LASTEXITCODE
