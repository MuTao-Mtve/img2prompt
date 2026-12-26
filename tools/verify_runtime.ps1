# Verify the bundled Electron runtime against tools/runtime-manifest.json.
# Exits non-zero on version or SHA-256 mismatch.
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\verify_runtime.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\verify_runtime.ps1 -Root D:\img2prompt

param(
    [string]$Root = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = 'Stop'
$rootFull = (Resolve-Path -LiteralPath $Root).Path
$manifestPath = Join-Path $rootFull 'tools\runtime-manifest.json'
if (-not (Test-Path -LiteralPath $manifestPath)) {
    throw "Missing manifest: $manifestPath"
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
$entry = $manifest.electron
if (-not $entry) { throw 'Manifest has no electron entry.' }

$exe = Join-Path $rootFull ($entry.path -replace '/', '\')
if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
    throw "Electron binary not found: $exe"
}
$versionFile = Join-Path (Split-Path -Parent $exe) 'version'
if (-not (Test-Path -LiteralPath $versionFile)) {
    throw "Electron version file not found: $versionFile"
}
$version = (Get-Content -LiteralPath $versionFile -Raw).Trim()
if ($version -ne $entry.binary_version) {
    throw "Electron binary version mismatch: expected $($entry.binary_version), got $version"
}

$actual = (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash.ToLowerInvariant()
if ($actual -ne $entry.sha256) {
    throw "Electron SHA-256 mismatch: expected $($entry.sha256), got $actual"
}

$pkgPath = Join-Path $rootFull 'node_modules\electron\package.json'
if (Test-Path -LiteralPath $pkgPath) {
    $pkg = Get-Content -LiteralPath $pkgPath -Raw | ConvertFrom-Json
    if ($pkg.version -ne $entry.package_version) {
        throw "Electron package version mismatch: expected $($entry.package_version), got $($pkg.version)"
    }
}

Write-Host "Electron runtime OK: $version sha256=$actual"
exit 0
