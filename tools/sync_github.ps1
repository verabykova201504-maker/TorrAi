# One-command GitHub sync for TorrAi (rules W1-W7).
# Usage:
#   powershell -File tools/sync_github.ps1 -Message "docs: update architecture"
#   powershell -File tools/sync_github.ps1 -Message "feat: ..." -SkipTests
param(
    [Parameter(Mandatory = $true)]
    [string]$Message,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $root

Write-Host "==> Docs check (W6)"
python tools/check_docs.py
if ($LASTEXITCODE -ne 0) {
    throw "docs check failed; fix issues before pushing"
}

if (-not $SkipTests) {
    Write-Host "==> Unit tests (W6)"
    python -m unittest discover -s tests
    if ($LASTEXITCODE -ne 0) {
        throw "tests failed; fix them before pushing"
    }
}

Write-Host "==> Stage changes (W2)"
git add -A
git diff --cached --quiet
if ($LASTEXITCODE -eq 0) {
    Write-Host "Nothing to commit; repository is already up to date."
    exit 0
}

Write-Host "==> Commit (W2)"
git commit -m $Message
if ($LASTEXITCODE -ne 0) {
    throw "commit failed"
}

Write-Host "==> Push to origin/main (W3)"
git push origin main
if ($LASTEXITCODE -ne 0) {
    throw "push failed; check the remote and authentication"
}

Write-Host "Done: documentation checked, commit created and pushed."
