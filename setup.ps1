# AI Office 2.0 - one-shot setup for Windows.
# Run from the project folder:  .\setup.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Step($text) { Write-Host "`n==> $text" -ForegroundColor Cyan }

Step "Checking python, node, git"
foreach ($tool in "python", "node", "npm", "git") {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        Write-Host "Missing: $tool. Close PowerShell, open a new one and run .\setup.ps1 again." -ForegroundColor Red
        exit 1
    }
}
python --version
node --version

Step "Creating virtual environment .venv"
if (-not (Test-Path ".venv")) { python -m venv .venv }
. .\.venv\Scripts\Activate.ps1

Step "Installing Python packages"
python -m pip install --upgrade pip -q
python -m pip install -r requirements.txt -q

Step "Running tests"
python -m pytest -q tests
if ($LASTEXITCODE -ne 0) {
    Write-Host "Tests failed. Send this output to Claude." -ForegroundColor Red
    exit 1
}

Step "Installing Claude Code"
if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
    npm install -g @anthropic-ai/claude-code
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                [Environment]::GetEnvironmentVariable("Path", "User")
}
claude --version

if (-not (Test-Path ".env")) {
    Copy-Item .env.example .env
    Write-Host "`nCreated .env from .env.example - fill it in next." -ForegroundColor Yellow
}

Write-Host "`nDONE. Next: run 'claude', log in with your Claude subscription, then type /exit." -ForegroundColor Green
