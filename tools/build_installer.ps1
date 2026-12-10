# OPS-07: сборка Windows-установщика TorrAi (Inno Setup).
# Использование: powershell -File tools/build_installer.ps1 [-SkipPortableBuild]
# Требуется: tools/build_portable.ps1 уже собран ИЛИ соберётся здесь;
# ISCC.exe ищется в PATH и стандартных местах установки Inno Setup 6.
param([switch]$SkipPortableBuild)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $root

$exe = Join-Path $root "dist\TorrAi\TorrAi.exe"
if (-not (Test-Path $exe) -and -not $SkipPortableBuild) {
    Write-Host "==> Portable build not found, building it first"
    & (Join-Path $root "tools\build_portable.ps1")
}
if (-not (Test-Path $exe)) {
    throw "portable build missing: $exe (run tools/build_portable.ps1 first)"
}

$iscc = $null
foreach ($candidate in @(
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe",
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
)) {
    if (Test-Path $candidate) { $iscc = $candidate; break }
}
if (-not $iscc) {
    $isccCmd = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($isccCmd) { $iscc = $isccCmd.Source }
}
if (-not $iscc) {
    throw "ISCC.exe not found. Install Inno Setup 6: winget install --id JRSoftware.InnoSetup -e"
}

Write-Host "==> Compiling installer with $iscc"
& "$iscc" (Join-Path $root "tools\installer.iss")
if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed" }

$setup = Join-Path $root "dist\TorrAi-Setup.exe"
if (-not (Test-Path $setup)) { throw "installer artifact missing: $setup" }
Write-Host ("Done: dist\TorrAi-Setup.exe ({0:N1} MB)" -f ((Get-Item $setup).Length / 1MB))
