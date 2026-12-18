#Requires -Version 5.1
<#
.SYNOPSIS
    Reproducible Windows release build for N13 Download Manager.
.DESCRIPTION
    1. Cleans old PyInstaller / installer artifacts (Windows release only;
       unrelated release assets such as the Android APK are preserved).
    2. Builds the one-dir PyInstaller bundle (dist\N13\N13.exe).
    3. Rejects a bundle that still contains development files.
    4. Compiles the Inno Setup installer (release\N13-Download-Manager-Setup.exe).
    5. Writes the SHA-256 checksum required by the updater.
    6. Prints the final installer path.
#>
param(
    [string]$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
)

$ErrorActionPreference = "Stop"

$PyInstaller = Join-Path $Root ".venv\Scripts\pyinstaller.exe"
$ISCC        = Join-Path $Root "build\tools\InnoSetup7\ISCC.exe"
$Spec        = Join-Path $Root "build\n13.spec"
$ISS         = Join-Path $Root "installer\N13-Setup.iss"

function Test-Tool {
    param([string]$Path, [string]$Name)
    if (!(Test-Path $Path)) {
        throw "$Name not found at: $Path`nRun: .venv\Scripts\python -m pip install pyinstaller`nand download/install Inno Setup 7 to build\tools\InnoSetup7"
    }
}

Test-Tool $PyInstaller "PyInstaller"
Test-Tool $ISCC "Inno Setup compiler (ISCC.exe)"

# Generate version files from the single source of truth.
& (Join-Path $Root ".venv\Scripts\python.exe") (Join-Path $Root "build\generate_version_files.py")
if ($LASTEXITCODE -ne 0) { throw "Version file generation failed" }

function Remove-BuildPath {
    param([string]$Path)
    # Refuse to recurse outside the repository root (defensive; never needed
    # in normal use, but protects against a mistyped -Root).
    $full = [System.IO.Path]::GetFullPath($Path)
    $rootFull = [System.IO.Path]::GetFullPath($Root).TrimEnd('\') + '\'
    if (!$full.StartsWith($rootFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove path outside repository root: $full"
    }
    if (Test-Path -LiteralPath $full) {
        Write-Host "Removing $full ..." -ForegroundColor DarkGray
        Remove-Item -LiteralPath $full -Recurse -Force
    }
}

# Clean only this build's artifacts.  release\ also holds unrelated assets
# (for example the Android APK); never delete the whole directory.
Remove-BuildPath (Join-Path $Root "build\n13")
Remove-BuildPath (Join-Path $Root "dist\N13")
foreach ($name in @("N13-Download-Manager-Setup.exe", "N13-Download-Manager-Setup.exe.sha256.txt",
                    "N13-Download-Manager-Setup.msi", "N13-Download-Manager-Setup.msi.sha256.txt")) {
    $artifact = Join-Path $Root "release\$name"
    if (Test-Path -LiteralPath $artifact) {
        Write-Host "Removing $artifact ..." -ForegroundColor DarkGray
        Remove-Item -LiteralPath $artifact -Force
    }
}

# Build the PyInstaller one-dir bundle.
Write-Host "Building PyInstaller bundle ..." -ForegroundColor Cyan
& $PyInstaller $Spec --clean -y --distpath (Join-Path $Root "dist") --workpath (Join-Path $Root "build\n13")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed (exit $LASTEXITCODE)" }

$bundle = Join-Path $Root "dist\N13"
$exe = Join-Path $bundle "N13.exe"
if (!(Test-Path -LiteralPath $exe)) { throw "Expected executable not found: $exe" }

# A production bundle must not expose the development repository: no project
# sources, tests, build scripts, docs, installer sources, VCS metadata or raw
# .py files anywhere in the installed payload.
$forbiddenAnywhere = @("tests", "test", ".git", ".github", "android", "installer",
                       "docs", "build", ".venv", "__pycache__")
$foundDirs = Get-ChildItem -LiteralPath $bundle -Recurse -Directory -Force |
    Where-Object { $forbiddenAnywhere -contains $_.Name }
if ($foundDirs) {
    throw "Bundle contains development directories: $($foundDirs.FullName -join ', ')"
}
# The project's own Python packages must never appear as loose directories;
# _internal\ui is the legitimate frontend asset folder, so only core/config/
# browser/batch/projects/tools are checked there.
$forbiddenInternal = @("core", "config", "browser", "batch", "projects", "tools")
$internalRoot = Join-Path $bundle "_internal"
if (Test-Path -LiteralPath $internalRoot) {
    $foundInternal = Get-ChildItem -LiteralPath $internalRoot -Directory -Force |
        Where-Object { $forbiddenInternal -contains $_.Name }
    if ($foundInternal) {
        throw "Bundle contains project source directories: $($foundInternal.FullName -join ', ')"
    }
}
$foundPy = Get-ChildItem -LiteralPath $bundle -Recurse -File -Force -Filter *.py
if ($foundPy) {
    throw "Bundle exposes raw Python source: $($foundPy.FullName -join ', ')"
}
# Never ship machine-local extension settings.  token.json is intentionally
# ignored by Git, but PyInstaller otherwise copies the whole extension folder.
$foundTokens = Get-ChildItem -LiteralPath $bundle -Recurse -File -Force |
    Where-Object { $_.Name -ieq "token.json" -or $_.Name -ilike "*.token.json" }
if ($foundTokens) {
    throw "Bundle contains local extension configuration: $($foundTokens.FullName -join ', ')"
}
$forbiddenRootFiles = @("*.spec", "requirements.txt", "PACKAGING.md", "PROJECT_MAP.md",
                        "README.md", "SECURITY.md", ".gitignore")
$foundFiles = @()
foreach ($pattern in $forbiddenRootFiles) {
    $foundFiles += Get-ChildItem -LiteralPath $bundle -File -Force -Filter $pattern
}
if ($foundFiles.Count -gt 0) {
    throw "Bundle contains development files: $($foundFiles.FullName -join ', ')"
}
foreach ($required in @(
    "_internal\ui\frontend\index.html",
    "_internal\extension\manifest.json",
    "_internal\assets\icon.ico",
    "_internal\assets\icons\themes\n13-crimson.ico",
    "_internal\assets\icons\themes\n13-obsidian-256.png"
)) {
    $path = Join-Path $bundle $required
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "Bundle is missing required file resource: $required"
    }
}

# A directory named manifest.json would pass Test-Path but cannot be loaded by
# Chrome.  Validate the complete packaged extension tree with the same production
# validator used by install/repair, including every manifest-referenced file.
$python = Join-Path $Root ".venv\Scripts\python.exe"
$extensionValidator = "from browser.extension_locator import validate_extension_dir as v; from pathlib import Path; import sys; ok, why = v(Path(sys.argv[1])); print(why); raise SystemExit(0 if ok else 1)"
& $python -c $extensionValidator (Join-Path $internalRoot "extension")
if ($LASTEXITCODE -ne 0) {
    throw "Packaged extension template failed validation (see message above)."
}

$expectedVersion = (Get-Content -LiteralPath (Join-Path $Root "build\version.txt") -Raw).Trim()
$builtVersion = (Get-Item -LiteralPath $exe).VersionInfo.ProductVersion
if ($builtVersion -and !$builtVersion.StartsWith($expectedVersion)) {
    throw "Executable version $builtVersion does not match build\version.txt ($expectedVersion)"
}
Write-Host "Built: $exe (version $builtVersion)" -ForegroundColor Green

# Compile the installer.
Write-Host "Compiling Inno Setup installer ..." -ForegroundColor Cyan
New-Item -ItemType Directory -Path (Join-Path $Root "release") -Force | Out-Null
& $ISCC $ISS
if ($LASTEXITCODE -ne 0) { throw "Inno Setup compiler failed (exit $LASTEXITCODE)" }

$installer = Join-Path $Root "release\N13-Download-Manager-Setup.exe"
if (!(Test-Path -LiteralPath $installer)) { throw "Expected installer not found: $installer" }

# The updater refuses to install without an official SHA-256 asset.
$checksum = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash.ToLowerInvariant()
$checksumFile = "$installer.sha256.txt"
"$checksum  N13-Download-Manager-Setup.exe" | Set-Content -LiteralPath $checksumFile -Encoding ascii

Write-Host "`nBuilding Windows Installer MSI from the same validated bundle ..." -ForegroundColor Cyan
& (Join-Path $Root "build\scripts\build_msi.ps1") -Root $Root
$msi = Join-Path $Root "release\N13-Download-Manager-Setup.msi"
if (!(Test-Path -LiteralPath $msi)) { throw "Expected MSI not found after build: $msi" }

$combined = Join-Path $Root "release\SHA256SUMS.txt"
@(
    "$checksum  N13-Download-Manager-Setup.exe"
    "$((Get-FileHash -LiteralPath $msi -Algorithm SHA256).Hash.ToLowerInvariant())  N13-Download-Manager-Setup.msi"
) | Set-Content -LiteralPath $combined -Encoding ascii

Write-Host "`nRelease build complete." -ForegroundColor Green
Write-Host $installer
Write-Host "SHA-256: $checksum"
Write-Host $msi
Write-Host "SHA-256: $((Get-FileHash -LiteralPath $msi -Algorithm SHA256).Hash.ToLowerInvariant())"
Write-Host "Combined checksums: $combined"
