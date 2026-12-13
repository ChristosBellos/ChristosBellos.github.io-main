# Refresh team stats, update basketball.db, and rewrite stats-data.json.
# Does not commit or push. Publish from VS Code Source Control when you are ready.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = $null
foreach ($candidate in @("py", "python")) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) {
        $python = $candidate
        break
    }
}
if (-not $python) {
    throw "Python was not found. Install Python 3.11+ from https://www.python.org/downloads/ and tick 'Add python.exe to PATH'."
}

$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "Creating virtual environment in .venv ..."
    if ($python -eq "py") {
        py -3 -m venv .venv
    } else {
        python -m venv .venv
    }
}

& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install -r requirements.txt
& $venvPython scraper.py

Write-Host ""
Write-Host "Local files updated: data\basketball.db and stats-data.json"
Write-Host "To publish thesixthman.gr, commit those files in VS Code and push to origin/main."
