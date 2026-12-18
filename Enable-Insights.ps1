$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$Python = if (Test-Path '.venv\Scripts\python.exe') { '.\.venv\Scripts\python.exe' } else { 'python' }
& $Python enable_insights.py
if ($LASTEXITCODE -ne 0) { throw 'Application Insights setup failed. See the error above.' }
