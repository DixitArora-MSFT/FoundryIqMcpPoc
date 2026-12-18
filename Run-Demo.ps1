param([string]$Question)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$Python = if (Test-Path '.venv\Scripts\python.exe') { '.\.venv\Scripts\python.exe' } else { 'python' }
if ($Question) {
    & $Python demo.py $Question
} else {
    & $Python demo.py
}
if ($LASTEXITCODE -ne 0) { throw 'Demo failed. See the error above.' }
