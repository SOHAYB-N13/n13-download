# N13 Download Manager — Windows Packaging & Installation

This document describes how N13 is packaged, installed, upgraded and
uninstalled on Windows.

## Requirements (build machine only)

- Windows 10/11 64-bit development machine
- Python 3.12+ with a project virtual environment at `.venv`
- PyInstaller 6.x installed in `.venv`
- Inno Setup 7 (ISCC.exe) at `build\tools\InnoSetup7`
- WiX Toolset 6.0.2 CLI (`wix.exe`; `dotnet tool install wix --tool-path build\tools\wix6 --version 6.0.2`)

The **installed** application does not require Python, PyInstaller, Inno Setup
or any development tool on the user's computer.

## One-step build

From the repository root in PowerShell:

```powershell
.venv\Scripts\python -m pip install -r requirements.txt pyinstaller
build\scripts\build_release.ps1
```

The script produces:

- `dist\N13\N13.exe` — the production one-dir application bundle
- `release\N13-Download-Manager-Setup.exe` — the Windows installer
- `release\N13-Download-Manager-Setup.exe.sha256.txt` — checksum required by
  the auto-updater
- `release\N13-Download-Manager-Setup.msi` — the genuine per-user Windows
  Installer package built with WiX 6.0.2
- `release\N13-Download-Manager-Setup.msi.sha256.txt` — MSI checksum
- `release\SHA256SUMS.txt` — checksums for both final installers

The script refuses to produce an installer if the bundle exposes raw project
sources, tests, build scripts, documentation, VCS metadata or unrelated
development folders.

## Packaging approach

**PyInstaller one-dir bundle + Inno Setup LZMA2 installer.**

Reasons:

- Python modules are compiled into `PYZ-00.pyz` inside `_internal`; the
  project's own `.py` sources are not shipped as loose files.
- One-dir avoids extracting the whole runtime to `%TEMP%` on every launch.
  This matters because the `dldm://` protocol handler and the Chrome native
  messaging host start `N13.exe` frequently; a one-file build would pay the
  extraction cost on every browser action.
- Subprocesses (`--native-host`, `--install-extension`, `--update-now`),
  WebView2/pywebview, pythonnet, tkinter dialogs and the download engine all
  work from the same bundle.
- Inno Setup compresses the bundle with LZMA2 + solid compression, so the
  installed size is much smaller than the unpacked directory.

Development-only packages (comtypes/pywinauto test suites, `tests/`, build
tooling) are excluded by `build/n13.spec`. Third-party runtime libraries are
kept; their presence is normal for a bundled desktop application. Local
extension configuration (`extension/token.json` / `*.token.json`) is never
bundled; the build script fails if it appears. Theme-aware `.ico`/`.png` files
under `assets/icons/themes` are included for runtime window/tray icons.

The **same validated PyInstaller directory** is packaged by both formats:
Inno Setup produces the EXE and WiX produces a real Windows Installer database
(embedded cabinet, Windows Installer tables, MSI OLE compound-file header and
ICE validation). The MSI is not a renamed EXE.

## MSI installer

`N13-Download-Manager-Setup.msi` is a per-user x64 MSI: it installs to
`%LOCALAPPDATA%\Programs\N13 Download Manager` without elevation and uses the
same product name, publisher `N13`, version, icon, protocol registration and
Start Menu shortcut as the EXE. It does not offer the EXE's optional all-users
mode or optional desktop shortcut; the EXE remains the full-featured default
channel. Both formats are unsigned.

Install interactively by double-clicking the MSI, or silently:

```powershell
msiexec.exe /i N13-Download-Manager-Setup.msi /qn /norestart
```

Uninstall from Installed Apps or with `msiexec.exe /x` using the product code
shown by `Get-Package -Name "N13 Download Manager"` (or from the MSI's MSI
product metadata). MSI upgrades use one UpgradeCode for the Windows Installer
family and a MajorUpgrade; a v1.5.6 MSI cannot be installed over an existing
Inno/EXE installation. Uninstall the EXE copy first, or use the EXE installer
for an in-place EXE upgrade. Conversely, the revised EXE installer refuses to
install over an MSI-owned copy. This prevents duplicate installations and
conflicting uninstall/protocol registrations. There was no earlier published
MSI release; EXE users keep upgrading through the EXE channel. User data under
`%LOCALAPPDATA%\N13` is outside the MSI component tree and is preserved.

The MSI removes its installed files, Start Menu shortcut, `dldm://` registration
and per-user native-host registry entries on a normal uninstall. It never
includes `%LOCALAPPDATA%\N13` in its installed payload or delete actions.

The build runs standard WiX ICE validation while suppressing only the
per-user-profile rules ICE38, ICE64 and ICE91, which assume machine-wide file
components; per-user file-keyed components are deliberate. The release
acceptance test installs, repairs/upgrades and uninstalls the actual MSI, checks
the leftover files/registry/directories, and verifies user data is unchanged.

Packaging is **not encryption**. The PYZ archive and the installer compression
make casual inspection harder, but they do not cryptographically protect the
Python code. No such claim is made.

## Installation

### Default location

```
{autopf}\N13 Download Manager
```

`{autopf}` is the standard Inno Setup constant:

- per-user install (default): `%LOCALAPPDATA%\Programs\N13 Download Manager`
- all-users install (administrator override): `%ProgramFiles%\N13 Download Manager`

The MSI uses the same per-user destination
`%LOCALAPPDATA%\Programs\N13 Download Manager`.

No drive letter, username or developer path is hardcoded. The installer:

- shows the directory page and accepts any local path,
- supports spaces, Unicode/Persian characters and drives other than C:,
- remembers the previous directory on upgrade (`UsePreviousAppDir=yes`),
- refuses to run while N13 is running (`AppMutex`).

### Privilege model

The default is a **per-user installation** (`PrivilegesRequired=lowest`), which
needs no UAC prompt and writes only to the current user's profile. The standard
Inno Setup "Install for all users" override is enabled; choosing it goes through
the normal Windows UAC elevation flow and installs under `%ProgramFiles%`.

No security mechanism is bypassed, weakened or silently elevated.

### Registration

- Start Menu shortcut: `N13 Download Manager`
- Start Menu uninstall shortcut: `Uninstall N13 Download Manager`
- Optional desktop shortcut (unchecked by default)
- Installed Apps / Apps & Features entry with name, publisher, version and icon
- Per-user `dldm://` protocol registration:
  `"{app}\N13.exe" "%1"`
- Per-user Chrome/Edge native-messaging registration is created by the
  application on first run (see the extension audit below)

## User data locations

All writable user data lives outside the installation directory:

```
%LOCALAPPDATA%\N13\
    config\        config.json, ui_prefs.json
    data\          downloads.db (SQLite, WAL)
    saved_links\   batch URL lists and batch resume state
    logs\          application logs
    native_host\   native-messaging manifest + launcher
    chrome_extension\  regenerable extension copy (when needed)
```

The application never writes configuration, databases or logs into `{app}`.
Downloads go wherever the user chose in N13's settings; a user who deliberately
selects the installation directory as a download destination would of course
place those files there.

## Uninstall

The standard Inno Setup uninstaller (`unins000.exe`, registered in Installed
Apps) removes:

- files installed under `{app}`,
- Start Menu and desktop shortcuts,
- the per-user `dldm://` registration,
- Chrome/Edge native-messaging registry entries for `com.n13.download_manager`,
- the regenerable extension copy under `{app}` (if any).

It **never** deletes `%LOCALAPPDATA%\N13` or any other user-data location. The
completion message tells the user exactly where their data was preserved. There
is no silent data-removal option; users who want to erase their data can delete
that folder manually.

The MSI uninstaller removes only the components it installed/owns under its
per-user installation directory and the same protocol/native-host registrations.
It also never targets `%LOCALAPPDATA%\N13` user data.

Upgrades and uninstalls tolerate already-missing files and shortcuts. If an
older build left a machine-wide `dldm://` registration, it is removed only when
it is recognisably an N13 registration.

## Updates

See `docs/UPDATE_SYSTEM.md`. Updates run the new installer as an **in-place
upgrade** into the exact directory detected from the running `N13.exe`. They do
not uninstall first and do not delete or recreate `%LOCALAPPDATA%\N13`.

These automatic updates use the EXE checksum asset and apply to EXE-channel
installations. MSI-channel installations upgrade via a newer MSI with the same
UpgradeCode (not via the EXE auto-updater).

## WebView2 runtime

The GUI requires the Microsoft Edge WebView2 Runtime. Windows 11 ships it by
default; most updated Windows 10 systems also have it. The installer detects
WebView2 (machine-wide and per-user) and, if missing, offers to open the
download page. Silent installs log the finding and continue; the application
reports the missing runtime itself.

## Version source of truth

Edit `core/version.py`, then rebuild. `build/generate_version_files.py`
regenerates `build/version.txt` and `build/version_info.txt`. The same version is
applied to:

- `N13.exe` VERSIONINFO
- Inno Setup metadata
- WiX MSI Package/ARP metadata (`Version` passed from `build/version.txt` as
  four-part `1.5.6.0`)
- Installed Apps entry
- installer filename

The build script verifies that the compiled EXE version matches
`build/version.txt`.

## Browser extension (read-only audit)

The extension files under `extension/` and `chrome_extension/` are not modified
by the Windows packaging work. Audit findings:

- The extension code/manifest contains no developer username, drive letter or
  install path. It talks to `http://127.0.0.1:6868` and native messaging. The
  packaged icon assets were refreshed for consistency; extension permissions,
  messaging, profile and registration behavior were not changed.
- Native-messaging registration is derived at runtime from the running
  `N13.exe`, the per-user data directory, and extension IDs discovered from
  Chrome/Edge profiles. It is per-user (HKCU), needs no administrator rights,
  and is recomputed if the installation moves.
- An unpacked Chrome extension's ID is derived from its folder path. Installing
  N13 elsewhere changes that ID, but the application re-discovers loaded
  extension IDs on startup and rewrites the native host manifest, so the
  integration remains functional after a move.
- When the installation directory is writable, the application may create a
  regenerable extension copy under `{app}\_internal\chrome_extension` and mirror
  the live token there. That copy contains no unique user data and is removed on
  uninstall/upgrade. It is regenerated from the bundled template and
  `%LOCALAPPDATA%\N13\config\config.json`.

No extension code, manifest, permissions, profile or registration logic was
changed as part of this work.

## Known limitations

- Both installer formats and the executable are not code-signed; Windows
  SmartScreen may show a warning until a signing certificate is configured.
- The MSI is per-user x64 only (no all-users mode or optional desktop shortcut);
  use the EXE installer for those choices. Only one installer format may own the
  installation at a time.
- WebView2 must be present (or installed) for the GUI.
- The bundle is one-dir and installs roughly 60 MB (compressed by Inno Setup).
- A fully interrupted update may require re-running the installer; the
  in-place design leaves user data untouched and the installer can be retried.
