#requires -Version 5.1
<#
Build the Windows portable release from a clean clone of img2prompt.

What it does:
  1. npm ci (if node_modules/electron or rcedit is missing)
  2. creates .venv-qwen (Python 3.12) and installs requirements.txt if missing
  3. copies Electron + backend/frontend source + hf_vision adapter + portable Python runtime
  4. stamps the exe with icon/product metadata (rcedit)
  5. zips the staged folder with UTF-8 file names and writes SHA256SUMS.txt

Requirements: Windows x64, Node.js + npm, Python 3.12 (only needed when creating the venv).
First run downloads Electron and Python/torch packages (several GB); later runs reuse them.

Usage:
  npm run build:release
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts/build-release.ps1
  ... -VenvDir D:\path\to\.venv-qwen -SkipInstall -OutputDir .\dist
#>
[CmdletBinding()]
param(
    [string]$OutputDir = '',
    [string]$VenvDir = '',
    [string]$PythonBase = '',
    [switch]$SkipInstall,
    [switch]$NoZip
)

$ErrorActionPreference = 'Stop'
# Some shells (IDE / agent terminals) export ELECTRON_RUN_AS_NODE=1, which makes
# Electron's npm postinstall behave like plain Node and skip downloading its binary.
$env:ELECTRON_RUN_AS_NODE = $null
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path

if (-not $OutputDir) { $OutputDir = Join-Path $RepoRoot 'dist' }
if (-not [IO.Path]::IsPathRooted($OutputDir)) { $OutputDir = Join-Path $RepoRoot $OutputDir }
$OutputDir = [IO.Path]::GetFullPath($OutputDir)
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

$pkg = Get-Content -LiteralPath (Join-Path $RepoRoot 'package.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$Version = [string]$pkg.version
$ProductName = [string]$pkg.productName
if (-not $ProductName) { $ProductName = [string]$pkg.name }
$StageName = "$ProductName-$Version"
$StageDir = Join-Path $OutputDir $StageName
$ExeName = "$ProductName.exe"

if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    throw 'Node.js is required to build (node was not found on PATH).'
}

function Test-PythonDeps {
    param([string]$Python)
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Python -c "import torch, transformers, PIL" *> $null
        $ok = ($LASTEXITCODE -eq 0)
    } catch {
        $ok = $false
    }
    $ErrorActionPreference = $old
    return $ok
}

function Find-Python312 {
    $probe = 'import sys; print(sys.version_info[0], sys.version_info[1], sys.executable, sep="|")'
    $candidates = @()
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'

    if ($env:I2P_PYTHON_312) { $candidates += $env:I2P_PYTHON_312 }
    try {
        $out = & py -3.12 -c $probe 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) { $candidates += ((($out | Select-Object -Last 1) -split '\|')[2]) }
    } catch { }
    foreach ($name in @('python', 'python3')) {
        try {
            $cmd = Get-Command $name -ErrorAction SilentlyContinue
            if ($cmd) {
                $out = & $cmd.Source -c $probe 2>$null
                if ($LASTEXITCODE -eq 0 -and $out) { $candidates += ((($out | Select-Object -Last 1) -split '\|')[2]) }
            }
        } catch { }
    }
    $ErrorActionPreference = $old

    foreach ($candidate in $candidates) {
        if (-not $candidate) { continue }
        try {
            $old = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            $out = & $candidate -c $probe 2>$null
            $code = $LASTEXITCODE
            $ErrorActionPreference = $old
            if ($code -eq 0 -and $out) {
                $parts = (($out | Select-Object -Last 1) -split '\|')
                if ([int]$parts[0] -eq 3 -and [int]$parts[1] -eq 12) { return $candidate }
            }
        } catch { $ErrorActionPreference = $old }
    }
    return $null
}

# --- 1. Node / Electron / rcedit -------------------------------------------------
$electronExe = Join-Path $RepoRoot 'node_modules\electron\dist\electron.exe'
$rceditPkg = Join-Path $RepoRoot 'node_modules\rcedit\package.json'
$electronPkg = Join-Path $RepoRoot 'node_modules\electron\package.json'
if (-not (Test-Path -LiteralPath $electronPkg) -or -not (Test-Path -LiteralPath $rceditPkg)) {
    if ($SkipInstall) {
        throw 'node_modules is incomplete (electron/rcedit packages missing). Run "npm ci" first or omit -SkipInstall.'
    }
    Write-Host '[deps] npm ci ...'
    Push-Location $RepoRoot
    try {
        $oldErr = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        & npm.cmd ci --no-audit --no-fund
        $npmCode = $LASTEXITCODE
        $ErrorActionPreference = $oldErr
        if ($npmCode -ne 0) { throw 'npm ci failed.' }
    } finally { Pop-Location; $ErrorActionPreference = 'Stop' }
}
# Electron 45 ships its downloader as the separate "install-electron" CLI (no npm
# postinstall hook), so fetch the runtime binary if npm ci did not place dist/.
if (-not (Test-Path -LiteralPath $electronExe)) {
    if ($SkipInstall) { throw 'Electron runtime binary is missing (node_modules\electron\dist\electron.exe). Run "node node_modules\electron\install.js" first or omit -SkipInstall.' }
    Write-Host '[deps] Downloading Electron runtime binary ...'
    $oldErr = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & node (Join-Path $RepoRoot 'node_modules\electron\install.js')
    $installCode = $LASTEXITCODE
    $ErrorActionPreference = $oldErr
    if ($installCode -ne 0 -or -not (Test-Path -LiteralPath $electronExe)) {
        throw 'Failed to download Electron runtime binary (node_modules\electron\install.js).'
    }
}

# --- 2. Python venv / dependencies ---------------------------------------------
if (-not $VenvDir) { $VenvDir = Join-Path $RepoRoot '.venv-qwen' }
if (-not [IO.Path]::IsPathRooted($VenvDir)) { $VenvDir = Join-Path $RepoRoot $VenvDir }
$VenvDir = [IO.Path]::GetFullPath($VenvDir)
$VenvPython = Join-Path $VenvDir 'Scripts\python.exe'

if (-not (Test-Path -LiteralPath $VenvPython)) {
    if ($SkipInstall) {
        throw "Python venv not found: $VenvPython. Create it first or omit -SkipInstall."
    }
    $py312 = Find-Python312
    if (-not $py312) {
        throw 'Python 3.12 was not found (required for torch/transformers wheels). Install Python 3.12, or pass -VenvDir pointing to an existing Python 3.12 venv with requirements installed.'
    }
    Write-Host "[deps] Creating venv with $py312 ..."
    & $py312 -m venv $VenvDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $VenvPython)) { throw 'Failed to create .venv-qwen.' }
}

if (-not (Test-PythonDeps $VenvPython)) {
    if ($SkipInstall) {
        throw 'Python packages (torch/transformers/Pillow) are missing in the venv. Install requirements.txt first or omit -SkipInstall.'
    }
    Write-Host '[deps] Installing Python requirements (several GB on first run) ...'
    $oldErr = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & $VenvPython -m pip install -r (Join-Path $RepoRoot 'requirements.txt')
    $pipCode = $LASTEXITCODE
    $ErrorActionPreference = $oldErr
    if ($pipCode -ne 0) { throw 'pip install -r requirements.txt failed.' }
    if (-not (Test-PythonDeps $VenvPython)) { throw 'Python dependencies are still incomplete after pip install.' }
}

# --- 3. Base Python for the portable runtime -----------------------------------
if (-not $PythonBase) {
    $cfg = Join-Path $VenvDir 'pyvenv.cfg'
    if (Test-Path -LiteralPath $cfg) {
        foreach ($line in Get-Content -LiteralPath $cfg) {
            if ($line -match '^\s*home\s*=\s*(.+?)\s*$') { $PythonBase = $Matches[1]; break }
        }
    }
    if (-not $PythonBase) {
        $old = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try { $PythonBase = ((& $VenvPython -c "import sys; print(sys.base_prefix)" 2>$null) | Select-Object -Last 1).Trim() } catch { }
        $ErrorActionPreference = $old
    }
}
if (-not $PythonBase -or -not (Test-Path -LiteralPath (Join-Path $PythonBase 'python.exe'))) {
    throw "Base Python not found. Pass -PythonBase <dir containing python.exe>."
}
$PythonBase = [IO.Path]::GetFullPath($PythonBase)
Write-Host "[info] Product: $ProductName $Version"
Write-Host "[info] Repo: $RepoRoot"
Write-Host "[info] Venv: $VenvDir"
Write-Host "[info] Base Python: $PythonBase"

# --- 4. Stage the portable folder ---------------------------------------------
if (Test-Path -LiteralPath $StageDir) { Remove-Item -LiteralPath $StageDir -Recurse -Force }
New-Item -ItemType Directory -Force -Path $StageDir | Out-Null

Write-Host '[build 1/5] Electron runtime ...'
$electronDir = Split-Path -Parent $electronExe
& robocopy $electronDir $StageDir /E /XD __pycache__ /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw 'robocopy Electron runtime failed.' }
if (Test-Path -LiteralPath (Join-Path $StageDir 'resources\default_app.asar')) {
    Remove-Item -LiteralPath (Join-Path $StageDir 'resources\default_app.asar') -Force
}
$exePath = Join-Path $StageDir 'electron.exe'
if (-not (Test-Path -LiteralPath $exePath)) { throw 'electron.exe missing after copying runtime.' }
Rename-Item -LiteralPath $exePath -NewName $ExeName
$exePath = Join-Path $StageDir $ExeName
if (-not (Test-Path -LiteralPath $exePath)) { throw 'Failed to rename electron.exe.' }

Write-Host '[build 2/5] Backend/frontend source and adapters ...'
& robocopy (Join-Path $RepoRoot 'app') (Join-Path $StageDir 'app') /E /XD __pycache__ /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw 'robocopy app failed.' }
New-Item -ItemType Directory -Force -Path (Join-Path $StageDir 'ui') | Out-Null
foreach ($f in @('index.html', 'app.js', 'style.css', 'startup.css', 'icon.svg')) {
    Copy-Item -LiteralPath (Join-Path $RepoRoot "ui\$f") -Destination (Join-Path $StageDir 'ui') -Force
}
New-Item -ItemType Directory -Force -Path (Join-Path $StageDir 'assets') | Out-Null
Copy-Item -LiteralPath (Join-Path $RepoRoot 'assets\icon.ico') -Destination (Join-Path $StageDir 'assets') -Force
New-Item -ItemType Directory -Force -Path (Join-Path $StageDir 'adapters\hf_vision') | Out-Null
Copy-Item -LiteralPath (Join-Path $RepoRoot 'adapters\hf_vision\adapter.json') -Destination (Join-Path $StageDir 'adapters\hf_vision') -Force
Copy-Item -LiteralPath (Join-Path $RepoRoot 'adapters\hf_vision\adapter.py') -Destination (Join-Path $StageDir 'adapters\hf_vision') -Force
$docsDir = Join-Path $RepoRoot 'docs'
if (-not (Test-Path -LiteralPath $docsDir)) { throw 'Missing docs directory.' }
Get-ChildItem -LiteralPath $docsDir -File | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $StageDir -Force
}
$licenseFile = Join-Path $RepoRoot 'LICENSE'
if (Test-Path -LiteralPath $licenseFile) {
    # Keep Electron's own LICENSE at the package root (Electron requires its
    # MIT notice to accompany the redistributed runtime). Ship the project's
    # MIT license alongside it under a distinct name.
    Copy-Item -LiteralPath $licenseFile -Destination (Join-Path $StageDir 'LICENSE-IMG2PROMPT') -Force
}

$resApp = Join-Path $StageDir 'resources\app'
New-Item -ItemType Directory -Force -Path (Join-Path $resApp 'electron') | Out-Null
Copy-Item -LiteralPath (Join-Path $RepoRoot 'electron\main.js') -Destination (Join-Path $resApp 'electron') -Force
Copy-Item -LiteralPath (Join-Path $RepoRoot 'electron\preload.js') -Destination (Join-Path $resApp 'electron') -Force
$appPkg = [ordered]@{
    name = 'img2prompt'
    productName = $ProductName
    version = $Version
    description = [string]$pkg.description
    author = [string]$pkg.author
    license = [string]$pkg.license
    main = 'electron/main.js'
}
$appPkgJson = ($appPkg | ConvertTo-Json -Depth 4) + "`n"
[IO.File]::WriteAllText((Join-Path $resApp 'package.json'), $appPkgJson, (New-Object System.Text.UTF8Encoding($false)))

Write-Host '[build 3/5] Portable Python runtime (this copies several GB) ...'
$runtimeDir = Join-Path $StageDir 'runtime'
& robocopy $PythonBase $runtimeDir /E /XD __pycache__ /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw 'robocopy base Python failed.' }
& robocopy (Join-Path $VenvDir 'Lib\site-packages') (Join-Path $runtimeDir 'Lib\site-packages') /E /XD __pycache__ /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw 'robocopy site-packages failed.' }
if (-not (Test-Path -LiteralPath (Join-Path $runtimeDir 'python.exe'))) { throw 'Portable runtime has no python.exe.' }

Write-Host '[build 4/5] Stamping exe metadata/icon ...'
# rcedit's native helper can fail to open non-ASCII executable paths on some Windows
# locales. Stamp a copy at an ASCII temp path, then copy it back over the exe.
$stampExe = Join-Path $env:TEMP ('img2prompt-build-' + [guid]::NewGuid().ToString('N') + '.exe')
Copy-Item -LiteralPath $exePath -Destination $stampExe -Force
try {
    & node (Join-Path $RepoRoot 'scripts\patch-exe.mjs') $stampExe (Join-Path $RepoRoot 'assets\icon.ico') $ProductName ([string]$pkg.description) ([string]$pkg.author) $Version
    $patchCode = $LASTEXITCODE
    if ($patchCode -ne 0) { throw 'rcedit metadata patch failed.' }
    Copy-Item -LiteralPath $stampExe -Destination $exePath -Force
} finally {
    if (Test-Path -LiteralPath $stampExe) { Remove-Item -LiteralPath $stampExe -Force }
}

$stageFiles = (Get-ChildItem -LiteralPath $StageDir -Recurse -File).Count
Write-Host "[build 5/5] Staged: $StageDir ($stageFiles files)"

if (-not $NoZip) {
    $zipPath = Join-Path $OutputDir "$StageName.zip"
    Write-Host "[zip] $zipPath"
    & $VenvPython (Join-Path $RepoRoot 'scripts\zip-release.py') $StageDir $zipPath $StageName
    if ($LASTEXITCODE -ne 0) { throw 'zip-release.py failed.' }
    $hash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLower()
    $sumLine = "$hash  $StageName.zip`n"
    [IO.File]::WriteAllText((Join-Path $OutputDir 'SHA256SUMS.txt'), $sumLine, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host ''
    Write-Host "DONE: $zipPath"
    Write-Host "DONE: $(Join-Path $OutputDir 'SHA256SUMS.txt')"
    Write-Host "SHA256: $hash"
} else {
    Write-Host "DONE (no zip): $StageDir"
}
