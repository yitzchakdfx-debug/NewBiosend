# Build the Power Supply ATE with PyInstaller.
#
# Usage (from repo root):
#     .\build.ps1
#
# Produces:
#     dist\PowerSupply_ATE\PowerSupply_ATE.exe   - launcher
#     dist\PowerSupply_ATE\_internal\...    - runtime (DLLs, pyd, bundled assets)
#     dist\PowerSupply_ATE\.env             - runtime config (copied in below)
#     build\                           - PyInstaller intermediates (safe to delete)
#
# Ship the WHOLE dist\PowerSupply_ATE folder (zip it). The user runs
# PowerSupply_ATE.exe inside the folder; on first launch the app creates a
# sibling 'data\' directory for the SQLite DB, PDF results, encrypted
# logs, and the app.lock single-instance file.
#
# Why onedir (folder) and not onefile (single .exe)? Antivirus engines
# (notably Avast/AVG IDP.HELU.*) heuristically flag PyInstaller onefile
# binaries because they self-extract to %TEMP% on every launch. Onedir
# avoids that pattern and ships unflagged on stock Windows 10/11.

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Get-PythonExe {
    $venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
    if (Test-Path $venvPython) { return $venvPython }
    $venvPython2 = Join-Path $PSScriptRoot "venv\Scripts\python.exe"
    if (Test-Path $venvPython2) { return $venvPython2 }
    return "python"
}

$py = Get-PythonExe
Write-Host "Using Python: $py"

# Make sure runtime deps and PyInstaller are present.
& $py -m pip install --disable-pip-version-check --quiet -r requirements.txt
& $py -m pip install --disable-pip-version-check --quiet "pyinstaller>=6.5"

# Clean previous build artifacts so stale data files don't sneak in.
if (Test-Path build) { Remove-Item -Recurse -Force build }
if (Test-Path dist)  { Remove-Item -Recurse -Force dist }

# Build using the spec (do NOT pass --onefile/--windowed etc. - those
# come from the spec).
& $py -m PyInstaller --noconfirm --clean PowerSupply_ATE.spec

$bundle = Join-Path $PSScriptRoot "dist\PowerSupply_ATE"
$exe    = Join-Path $bundle "PowerSupply_ATE.exe"
if (-not (Test-Path $exe)) {
    throw "Build finished but $exe was not produced. Check the PyInstaller output above."
}

# Ship .env NEXT TO the EXE (not inside _internal): at runtime env.py loads
# it from the install root - the folder the EXE lives in (see src\env.py).
# This is what makes the copied folder portable to another machine with its
# own config (VISA address, secrets, hardware backend).
$envSrc = Join-Path $PSScriptRoot ".env"
if (Test-Path $envSrc) {
    Copy-Item $envSrc (Join-Path $bundle ".env") -Force
    Write-Host "Bundled .env next to the EXE."
} else {
    Write-Warning "No .env found next to build.ps1 - the app will fall back to built-in defaults on the target machine."
}

$bundleSizeMB = [math]::Round(((Get-ChildItem -Recurse $bundle | Measure-Object Length -Sum).Sum) / 1MB, 1)
Write-Host ""
Write-Host "Done. Bundle folder: $bundle  ($bundleSizeMB MB total)"
Write-Host "Launcher: $exe"
Write-Host ""
Write-Host "To deploy on another machine: zip the dist\PowerSupply_ATE folder, copy it over, unzip anywhere, double-click PowerSupply_ATE.exe."
Write-Host "On first launch the app creates a sibling 'data\' folder for the database and reports."
