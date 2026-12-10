# OPS-03: портативная onedir-сборка TorrAi для Windows.
# Использование: powershell -File tools/build_portable.ps1 [-SkipInstall]
param([switch]$SkipInstall)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $root

if (-not $SkipInstall) {
    Write-Host "==> Installing runtime dependencies + PyInstaller"
    python -m pip install -r requirements.txt pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
}

Write-Host "==> Building portable TorrAi (PyInstaller onedir)"
python -m PyInstaller tools/build_portable.spec --noconfirm --clean
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

$exe = Join-Path $root "dist\TorrAi\TorrAi.exe"
if (-not (Test-Path $exe)) { throw "build artifact missing: $exe" }
$size = (Get-ChildItem (Join-Path $root "dist\TorrAi") -Recurse -File |
    Measure-Object Length -Sum).Sum / 1MB
Write-Host ("Done: dist\TorrAi\TorrAi.exe ({0:N1} MB total)" -f $size)
