# Vanar Order Dashboard - one-time installer for your Windows VPS.
# What it changes:
#   1. Copies the dashboard to C:\VanarDashboard (your saved settings there are kept)
#   2. Makes a private Python folder for the dashboard in C:\VanarDashboard\env,
#      copied from your normal Python (no download of Python). Your main Python
#      and OpenAlgo are not changed.
#   3. Installs the free Fyers library and its helpers into that folder only
#   4. Adds "Vanar Dashboard" to your Windows Startup folder, so it starts by itself
#      every time you sign in to the VPS (it runs hidden, no black window)
#   5. Puts a "Vanar Dashboard" shortcut on your desktop that opens it in Chrome
# It does not place any order and does not touch your Fyers account.

$ErrorActionPreference = "Continue"
$dest = "C:\VanarDashboard"
$src  = $PSScriptRoot
$url  = "http://127.0.0.1:8765"
$envPy  = Join-Path $dest "env\Scripts\python.exe"
$envPyw = Join-Path $dest "env\Scripts\pythonw.exe"

function Fail($msg) { Write-Host $msg -ForegroundColor Red; Write-Host "Send Claude a photo of this window."; exit 1 }

Write-Host "Step 1 of 5: copying the dashboard to $dest ..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $dest | Out-Null
if ((Resolve-Path $src).Path -ne (Resolve-Path $dest).Path) {
    foreach ($f in "app.py","index.html","setup.bat","start.bat","install.bat","install.ps1","HOW-TO-SET-UP.txt","VERSION") {
        if (Test-Path (Join-Path $src $f)) { Copy-Item (Join-Path $src $f) (Join-Path $dest $f) -Force }
    }
}

Write-Host "Step 2 of 5: making the dashboard's Python folder..." -ForegroundColor Cyan
if (-not (Test-Path $envPy)) {
    & python -m venv (Join-Path $dest "env")
    if (-not (Test-Path $envPy)) { Fail "Could not make the Python folder. Is Python installed (python.org)?" }
}
& $envPy --version

Write-Host "Step 3 of 5: installing the Fyers library (about 1 minute)..." -ForegroundColor Cyan
& $envPy -m pip install --disable-pip-version-check --no-deps --upgrade fyers-apiv3
& $envPy -m pip install --disable-pip-version-check --upgrade aiohttp requests websocket-client aws-lambda-powertools setuptools
& $envPy -c "from fyers_apiv3 import fyersModel; print('Fyers library OK')"
if ($LASTEXITCODE -ne 0) { Fail "The Fyers library did not install." }

Write-Host "Step 4 of 5: adding auto-start and desktop shortcut..." -ForegroundColor Cyan
if (-not (Test-Path $envPyw)) { $envPyw = $envPy }
$shell = New-Object -ComObject WScript.Shell
$startup = [Environment]::GetFolderPath("Startup")
$lnk = $shell.CreateShortcut((Join-Path $startup "Vanar Dashboard.lnk"))
$lnk.TargetPath = $envPyw
$lnk.Arguments = "`"$dest\app.py`""
$lnk.WorkingDirectory = $dest
$lnk.Save()
$desktop = [Environment]::GetFolderPath("Desktop")
Set-Content -Path (Join-Path $desktop "Vanar Dashboard.url") -Value "[InternetShortcut]`r`nURL=$url`r`n"

Write-Host "Step 5 of 5: starting the dashboard..." -ForegroundColor Cyan
Start-Process -FilePath $envPyw -ArgumentList "`"$dest\app.py`"" -WorkingDirectory $dest -WindowStyle Hidden
Start-Sleep -Seconds 4
Start-Process $url

Write-Host ""
Write-Host "Done. The dashboard is open in your browser at $url" -ForegroundColor Green
Write-Host "Press Ctrl+D in Chrome to bookmark it. It will start by itself whenever you sign in to the VPS."
