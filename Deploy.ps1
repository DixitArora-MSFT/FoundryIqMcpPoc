param([switch]$ConfigureOnly)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
if (-not (Test-Path '.venv\Scripts\python.exe')) {
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Virtual environment creation failed.' }
}
& '.\.venv\Scripts\python.exe' -m pip install --quiet -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
if ($ConfigureOnly) {
    & '.\.venv\Scripts\python.exe' deploy.py --configure-only
} else {
    & '.\.venv\Scripts\python.exe' deploy.py
}
if ($LASTEXITCODE -ne 0) { throw 'Deployment failed. See the error above.' }
