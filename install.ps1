# Vanar Order Dashboard - one-time installer for your Windows VPS.
# What it changes:
#   1. Copies the dashboard to C:\VanarDashboard (your saved settings there are kept)
#   2. Installs the free Fyers library for Python (fyers-apiv3)
#   3. Adds "Vanar Dashboard" to your Windows Startup folder, so it starts by itself
#      every time you sign in to the VPS (it runs hidden, no black window)
#   4. Puts a "Vanar Dashboard" shortcut on your desktop that opens it in Chrome
# It does not place any order and does not touch your Fyers account.

$ErrorActionPreference = "Stop"
$dest = "C:\VanarDashboard"
$src  = $PSScriptRoot
$url  = "http://127.0.0.1:8765"

Write-Host "Checking Python..." -ForegroundColor Cyan
$pyExe = $null
try { $pyExe = (& python -c "import sys; print(sys.executable)" 2>$null).Trim() } catch {}
if (-not $pyExe -or -not (Test-Path $pyExe)) {
    Write-Host "Python was not found. Install Python 3.12 from python.org (tick 'Add python.exe to PATH'), then run install.bat again." -ForegroundColor Red
    exit 1
}
$pywExe = Join-Path (Split-Path $pyExe) "pythonw.exe"
if (-not (Test-Path $pywExe)) { $pywExe = $pyExe }
Write-Host "Using $pyExe"

Write-Host "Copying the dashboard to $dest ..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $dest | Out-Null
foreach ($f in "app.py","index.html","setup.bat","start.bat","install.bat","install.ps1","HOW-TO-SET-UP.txt","VERSION") {
    if ((Test-Path (Join-Path $src $f)) -and ((Resolve-Path $src).Path -ne (Resolve-Path $dest).Path)) {
        Copy-Item (Join-Path $src $f) (Join-Path $dest $f) -Force
    }
}

Write-Host "Installing the Fyers library..." -ForegroundColor Cyan
& $pyExe -m pip install --upgrade fyers-apiv3
if ($LASTEXITCODE -ne 0) { Write-Host "The Fyers library did not install. Send Claude a photo of this window." -ForegroundColor Red; exit 1 }

Write-Host "Adding auto-start and desktop shortcut..." -ForegroundColor Cyan
$shell = New-Object -ComObject WScript.Shell
$startup = [Environment]::GetFolderPath("Startup")
$lnk = $shell.CreateShortcut((Join-Path $startup "Vanar Dashboard.lnk"))
$lnk.TargetPath = $pywExe
$lnk.Arguments = "`"$dest\app.py`""
$lnk.WorkingDirectory = $dest
$lnk.Save()
$desktop = [Environment]::GetFolderPath("Desktop")
Set-Content -Path (Join-Path $desktop "Vanar Dashboard.url") -Value "[InternetShortcut]`r`nURL=$url`r`n"

Write-Host "Starting the dashboard..." -ForegroundColor Cyan
Start-Process -FilePath $pywExe -ArgumentList "`"$dest\app.py`"" -WorkingDirectory $dest -WindowStyle Hidden
Start-Sleep -Seconds 4
Start-Process $url

Write-Host ""
Write-Host "Done. The dashboard is open in your browser at $url" -ForegroundColor Green
Write-Host "Press Ctrl+D in Chrome to bookmark it. It will start by itself whenever you sign in to the VPS."
