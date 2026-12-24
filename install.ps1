# Vanar Order Dashboard - one-time installer for your Windows VPS.
# What it changes:
#   1. Copies the dashboard to C:\VanarDashboard (your saved settings there are kept)
#   2. Makes a separate Python 3.12 just for the dashboard in C:\VanarDashboard\.venv
#      (using the free "uv" tool; installs uv first if it is missing). Your main
#      Python and OpenAlgo are not changed.
#   3. Installs the free Fyers library into that separate Python
#   4. Adds "Vanar Dashboard" to your Windows Startup folder, so it starts by itself
#      every time you sign in to the VPS (it runs hidden, no black window)
#   5. Puts a "Vanar Dashboard" shortcut on your desktop that opens it in Chrome
# It does not place any order and does not touch your Fyers account.

$ErrorActionPreference = "Continue"
$dest = "C:\VanarDashboard"
$src  = $PSScriptRoot
$url  = "http://127.0.0.1:8765"
$venvPy  = Join-Path $dest ".venv\Scripts\python.exe"
$venvPyw = Join-Path $dest ".venv\Scripts\pythonw.exe"

function Fail($msg) { Write-Host $msg -ForegroundColor Red; Write-Host "Send Claude a photo of this window."; exit 1 }

Write-Host "Copying the dashboard to $dest ..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $dest | Out-Null
if ((Resolve-Path $src).Path -ne (Resolve-Path $dest).Path) {
    foreach ($f in "app.py","index.html","setup.bat","start.bat","install.bat","install.ps1","HOW-TO-SET-UP.txt","VERSION") {
        if (Test-Path (Join-Path $src $f)) { Copy-Item (Join-Path $src $f) (Join-Path $dest $f) -Force }
    }
}

Write-Host "Finding the uv tool..." -ForegroundColor Cyan
$useUvExe = $false
if (Get-Command uv -ErrorAction SilentlyContinue) { $useUvExe = $true }
else {
    & python -m uv --version 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "uv not found, installing it..."
        & python -m pip install --user --upgrade uv
        & python -m uv --version 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) { Fail "Could not install the uv tool." }
    }
}
function Uv { if ($useUvExe) { & uv @args } else { & python -m uv @args } }

if (-not (Test-Path $venvPy)) {
    Write-Host "Making a separate Python 3.12 for the dashboard (may download about 30 MB)..." -ForegroundColor Cyan
    Uv venv --python 3.12 (Join-Path $dest ".venv")
    if (-not (Test-Path $venvPy)) { Fail "Could not make the Python 3.12 folder." }
}

Write-Host "Installing the Fyers library..." -ForegroundColor Cyan
Uv pip install --python $venvPy --upgrade fyers-apiv3
& $venvPy -c "import fyers_apiv3" 2>$null
if ($LASTEXITCODE -ne 0) { Fail "The Fyers library did not install." }

Write-Host "Adding auto-start and desktop shortcut..." -ForegroundColor Cyan
if (-not (Test-Path $venvPyw)) { $venvPyw = $venvPy }
$shell = New-Object -ComObject WScript.Shell
$startup = [Environment]::GetFolderPath("Startup")
$lnk = $shell.CreateShortcut((Join-Path $startup "Vanar Dashboard.lnk"))
$lnk.TargetPath = $venvPyw
$lnk.Arguments = "`"$dest\app.py`""
$lnk.WorkingDirectory = $dest
$lnk.Save()
$desktop = [Environment]::GetFolderPath("Desktop")
Set-Content -Path (Join-Path $desktop "Vanar Dashboard.url") -Value "[InternetShortcut]`r`nURL=$url`r`n"

Write-Host "Starting the dashboard..." -ForegroundColor Cyan
Start-Process -FilePath $venvPyw -ArgumentList "`"$dest\app.py`"" -WorkingDirectory $dest -WindowStyle Hidden
Start-Sleep -Seconds 4
Start-Process $url

Write-Host ""
Write-Host "Done. The dashboard is open in your browser at $url" -ForegroundColor Green
Write-Host "Press Ctrl+D in Chrome to bookmark it. It will start by itself whenever you sign in to the VPS."
