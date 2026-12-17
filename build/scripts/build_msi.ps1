#Requires -Version 5.1
<#
.SYNOPSIS
    Build the genuine per-user x64 Windows Installer (MSI) package.
.DESCRIPTION
    Uses the official WiX Toolset 6.0.2 CLI to package the same production
    PyInstaller payload as the Inno Setup EXE.  No MSI is produced from a
    failed EXE release build: the main build script calls this after its
    bundle/EXE/version hygiene gates have passed.
#>
param(
    [string]$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path,
    [string]$Wix = ""
)

$ErrorActionPreference = "Stop"
if (!$Wix) {
    $Wix = Join-Path $Root "build\tools\wix6\wix.exe"
}
$Wxs = Join-Path $Root "installer\N13-Setup.wxs"
$InstallerDir = Join-Path $Root "installer"
$Intermediate = Join-Path $Root "build\msi"
$ReleaseDir = Join-Path $Root "release"
$Msi = Join-Path $ReleaseDir "N13-Download-Manager-Setup.msi"
$ChecksumFile = "$Msi.sha256.txt"
$ValidationLog = Join-Path $Root "build\_msi_validate.log"

if (!(Test-Path -LiteralPath $Wix)) {
    throw "WiX 6 CLI not found at: $Wix`nInstall WiX 6.0.2 into build\tools\wix6 (see PACKAGING.md)."
}
if (!(Test-Path -LiteralPath $Wxs)) { throw "MSI source not found: $Wxs" }

# Keep the Windows Installer version four-part.  The app's single source of
# truth remains core/version.py -> generated build/version.txt.
$version = (Get-Content -LiteralPath (Join-Path $Root "build\version.txt") -Raw).Trim()
if ($version -notmatch '^\d+\.\d+\.\d+$') {
    throw "Unexpected version format in build\version.txt: '$version'"
}
$msiVersion = "$version.0"

New-Item -ItemType Directory -Path $ReleaseDir -Force | Out-Null
foreach ($name in @("N13-Download-Manager-Setup.msi", "N13-Download-Manager-Setup.msi.sha256.txt")) {
    $artifact = Join-Path $ReleaseDir $name
    if (Test-Path -LiteralPath $artifact) {
        Remove-Item -LiteralPath $artifact -Force
    }
}
if (Test-Path -LiteralPath $Intermediate) {
    $resolved = [System.IO.Path]::GetFullPath($Intermediate)
    $rootPrefix = [System.IO.Path]::GetFullPath($Root).TrimEnd('\') + '\'
    if (!$resolved.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove MSI intermediate outside repository root: $resolved"
    }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}

Write-Host "Compiling WiX Windows Installer package ($msiVersion) ..." -ForegroundColor Cyan
# Run from installer/: the .wxs harvests ..\dist\N13 and embeds ..\assets\icon.ico.
Push-Location $InstallerDir
try {
    & $Wix build "N13-Setup.wxs" -arch x64 -d "Version=$msiVersion" `
        -ext WixToolset.Util.wixext `
        -o $Msi -intermediatefolder $Intermediate -pdbtype none
    if ($LASTEXITCODE -ne 0) { throw "WiX MSI build failed (exit $LASTEXITCODE)" }
} finally {
    Pop-Location
}
if (!(Test-Path -LiteralPath $Msi)) { throw "Expected MSI not found: $Msi" }

# Validate the database with Windows Installer best-practice ICEs.  ICE38,
# ICE64 and ICE91 are specific to user-profile file-keyed components: per-user
# MSI file components are supported and keyed by their installed file; the
# install, repair, upgrade and uninstall behavior is verified on the actual
# artifact by the release acceptance test.  All other standard ICEs remain.
& $Wix msi validate $Msi -sice ICE38 -sice ICE64 -sice ICE91 *> $ValidationLog
if ($LASTEXITCODE -ne 0) {
    if (Test-Path -LiteralPath $ValidationLog) {
        Get-Content -LiteralPath $ValidationLog -Tail 25 | Write-Host
    }
    throw "MSI ICE validation failed (exit $LASTEXITCODE); see $ValidationLog"
}

# A real MSI is an OLE compound document whose magic is D0 CF 11 E0 A1 B1 1A E1.
$stream = [System.IO.File]::OpenRead($Msi)
try {
    $header = New-Object byte[] 8
    [void]$stream.Read($header, 0, 8)
} finally {
    $stream.Dispose()
}
$expectedHeader = "D0-CF-11-E0-A1-B1-1A-E1"
$actualHeader = ($header | ForEach-Object { $_.ToString("X2") }) -join '-'
if ($actualHeader -ne $expectedHeader) {
    throw "MSI header check failed: $actualHeader"
}

$checksum = (Get-FileHash -LiteralPath $Msi -Algorithm SHA256).Hash.ToLowerInvariant()
"$checksum  N13-Download-Manager-Setup.msi" | Set-Content -LiteralPath $ChecksumFile -Encoding ascii
Write-Host "Built: $Msi (version $msiVersion)" -ForegroundColor Green
Write-Host "SHA-256: $checksum"
