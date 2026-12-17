# N13 Chrome extension mirror synchronizer.
#
# The canonical installable copy is chrome_extension/ (it carries the runtime
# token.json).  extension/ is the source template bundled by the build
# (n13.spec) and copied by browser/protocol.py create_chrome_extension().
#
# This script makes extension/ an exact mirror of chrome_extension/ EXCEPT
# token.json (which is generated per-install and must never ship in the
# template).  Run it after editing either directory:
#
#     powershell -ExecutionPolicy Bypass -File build\scripts\sync_extension.ps1
#
# Add -Verify to only report drift without writing.

param(
    [switch]$Verify
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$src  = Join-Path $root "chrome_extension"
$dst  = Join-Path $root "extension"

if (-not (Test-Path -LiteralPath $src)) { throw "Missing source: $src" }
if (-not (Test-Path -LiteralPath $dst)) { throw "Missing dest: $dst" }

# Files that are allowed to differ between the two mirrors.
$exclude = @("token.json")

$srcFiles = Get-ChildItem -Recurse -File -LiteralPath $src | Where-Object { $exclude -notcontains $_.Name }
$dstFiles = Get-ChildItem -Recurse -File -LiteralPath $dst | Where-Object { $exclude -notcontains $_.Name }

$diff = @()

# Files present in source but missing or different in dest.
foreach ($f in $srcFiles) {
    $rel = $f.FullName.Substring($src.Length + 1)
    $target = Join-Path $dst $rel
    if (-not (Test-Path -LiteralPath $target)) {
        $diff += "MISSING  $rel"
    } elseif ((Get-FileHash -LiteralPath $f.FullName).Hash -ne (Get-FileHash -LiteralPath $target).Hash) {
        $diff += "DIFFER   $rel"
    }
}

# Files present in dest but removed from source.
$srcRel = @($srcFiles | ForEach-Object { $_.FullName.Substring($src.Length + 1) })
foreach ($f in $dstFiles) {
    $rel = $f.FullName.Substring($dst.Length + 1)
    if ($srcRel -notcontains $rel) {
        $diff += "EXTRA    $rel"
    }
}

if ($diff.Count -eq 0) {
    Write-Host "Extension mirrors are in sync (excluding $($exclude -join ', '))."
    exit 0
}

Write-Host "Drift detected:" -ForegroundColor Yellow
$diff | ForEach-Object { Write-Host "  $_" }

if ($Verify) {
    exit 1
}

# Apply: mirror source -> dest, and drop extra files.
foreach ($f in $srcFiles) {
    $rel = $f.FullName.Substring($src.Length + 1)
    $target = Join-Path $dst $rel
    $dir = Split-Path -Parent $target
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    Copy-Item -LiteralPath $f.FullName -Destination $target -Force
}
foreach ($f in $dstFiles) {
    $rel = $f.FullName.Substring($dst.Length + 1)
    if ($srcRel -notcontains $rel) {
        Remove-Item -LiteralPath $f.FullName -Force
    }
}

Write-Host "Mirrored chrome_extension/ -> extension/ ($($srcFiles.Count) files)." -ForegroundColor Green
