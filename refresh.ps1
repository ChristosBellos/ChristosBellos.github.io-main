# Refresh team stats, update data\basketball.db and rewrite stats-data.json.
# Run it from VS Code: Ctrl+Shift+P -> Tasks: Run Task -> "Stats: refresh database + site".
# Add -Publish to also commit and push the two files to origin/main.
#   -SkipLogs   skip the per-game Euroleague/Eurocup download (faster)
#   -SkipSchedule  skip reading the domestic game schedule
#   -Only       comma separated league codes, e.g. -Only "greek_a1,euroleague"
param(
    [switch]$Publish,
    [switch]$SkipLogs,
    [switch]$SkipSchedule,
    [string]$Only = ""
)

# "Stop" turned every harmless line a program wrote to stderr (pip notices, log
# lines) into a fatal error in Windows PowerShell 5.1, so the refresh died early.
$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot
# Keep a log of every run (also for the scheduled task, whose window closes at once).
Start-Transcript -Path (Join-Path $PSScriptRoot "refresh.log") -Force | Out-Null
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$python = $null
foreach ($candidate in @("py", "python")) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) {
        $python = $candidate
        break
    }
}
if (-not $python) {
    Write-Host "Python was not found. Install Python 3.11+ from https://www.python.org/downloads/ and tick 'Add python.exe to PATH'." -ForegroundColor Red
    exit 2
}

$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "Creating virtual environment in .venv ..."
    if ($python -eq "py") { & py -3 -m venv .venv } else { & python -m venv .venv }
    if ($LASTEXITCODE -ne 0) { Write-Host "Could not create .venv" -ForegroundColor Red; exit 2 }
}

# Install packages only when requirements.txt changed, not on every run.
$requirements = Join-Path $PSScriptRoot "requirements.txt"
if (-not (Test-Path $requirements)) {
    Write-Host "requirements.txt is missing, so the packages (pandas ...) cannot be installed." -ForegroundColor Red
    exit 2
}
if (Test-Path $requirements) {
    $stamp = Join-Path $PSScriptRoot ".venv\requirements.hash"
    $hash = (Get-FileHash $requirements -Algorithm SHA256).Hash
    $stored = if (Test-Path $stamp) { (Get-Content $stamp -Raw).Trim() } else { "" }
    if ($hash -ne $stored) {
        Write-Host "Installing packages ..."
        & $venvPython -m pip install --disable-pip-version-check -q -r $requirements
        if ($LASTEXITCODE -ne 0) { Write-Host "pip install failed" -ForegroundColor Red; exit 2 }
        Set-Content -Path $stamp -Value $hash
    }
}

$arguments = @("-u", "refresh.py")
if ($SkipLogs) { $arguments += "--no-logs" }
if ($SkipSchedule) { $arguments += "--no-schedule" }
if ($Only) { $arguments += @("--only", $Only) }
& $venvPython @arguments
$code = $LASTEXITCODE

if ($code -ne 0 -and $code -ne 10) {
    Write-Host ""
    Write-Host "The refresh failed (exit code $code). Nothing was pushed to GitHub. See the lines above or refresh.log." -ForegroundColor Red
    exit 2
}
if ($code -eq 10) {
    Write-Host ""
    Write-Host "Some competitions could not be read. Their stored numbers were kept; see the FAIL lines above." -ForegroundColor Yellow
}

if ($Publish) {
    git add stats-data.json data/basketball.db
    git diff --cached --quiet
    if ($LASTEXITCODE -eq 0) {
        Write-Host "No changes to publish."
    } else {
        git commit -m ("Update stats " + (Get-Date -Format "yyyy-MM-dd HH:mm"))
        git push origin HEAD
        if ($LASTEXITCODE -ne 0) { Write-Host "git push failed" -ForegroundColor Red; exit 2 }
        Write-Host "Published to origin." -ForegroundColor Green
    }
} else {
    Write-Host ""
    Write-Host "Local files updated: data\basketball.db and stats-data.json"
    Write-Host "To publish, run the task 'Stats: refresh + publish site' or commit and push in VS Code."
}
exit $code
