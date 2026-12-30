param([string]$Python = '')
$ErrorActionPreference = 'Stop'
if (-not $Python) {
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $Python = & py.exe -3.12 -c 'import sys; print(sys.executable)'
    } elseif (Get-Command python.exe -ErrorAction SilentlyContinue) {
        $Python = (Get-Command python.exe).Source
    }
}
if (-not $Python -or -not (Test-Path -LiteralPath $Python)) {
    throw 'Use Setup.ps1 -Python with an absolute Python 3.12 executable path.'
}
& $Python -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else 1)'
if ($LASTEXITCODE -ne 0) { throw 'This build requires Python 3.12.' }
$venv = Join-Path $PSScriptRoot '.venv'
& $Python -m venv $venv
if ($LASTEXITCODE -ne 0) { throw 'venv creation failed' }
$venvPython = Join-Path $venv 'Scripts\python.exe'
$requirements = Join-Path $PSScriptRoot 'requirements.lock.txt'
if (-not (Test-Path -LiteralPath $requirements)) { $requirements = Join-Path $PSScriptRoot 'requirements.txt' }
& $venvPython -m pip install --disable-pip-version-check --no-cache-dir -r $requirements
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed' }
Write-Output "Ready: $venvPython"
