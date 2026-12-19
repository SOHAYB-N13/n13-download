# N13 Download Manager — Auto-Update System

## Overview

N13 uses GitHub Releases as the single official update source. The updater is
a small isolated component (`core/updater.py`) that:

1. Checks the configured repository for the latest stable release.
2. Compares semantic versions.
3. Detects the installed channel: MSI (`InstallChannel=MSI` under
   `HKCU\Software\N13\DownloadManagerInstalled`) or EXE.
4. Downloads the matching installer asset: `.msi` for MSI installations,
   `.exe` for EXE installations.
5. Verifies the SHA-256 checksum for that exact installer filename.
6. Writes and launches one independent PowerShell updater (`update.ps1`) that
   verifies the package again, acknowledges readiness, and performs the entire
   post-shutdown update and safe-shutdown path.

The update system is designed to be deterministic, lightweight, and safe: a
failed update check can never prevent N13 from launching or corrupt the current
installation.

## Version source of truth

The authoritative version is `VERSION` in `core/version.py`.

During the build, `build/generate_version_files.py` writes:

- `build/version.txt`
- `build/version_info.txt`

These are consumed by PyInstaller and Inno Setup so the EXE, installer, and
Add/Remove Programs all report the same version.

To bump the version, edit `core/version.py`, then rebuild.

## Required GitHub Release layout

Create a release with tag `vMAJOR.MINOR.PATCH` (for example `v1.1.0`).

Required assets:

- `N13-Download-Manager-Setup.exe` — the EXE installer
- `N13-Download-Manager-Setup.exe.sha256.txt` — SHA-256 checksum file
- `N13-Download-Manager-Setup.msi` — the MSI installer
- `N13-Download-Manager-Setup.msi.sha256.txt` — SHA-256 checksum file

Each checksum file must contain the 64-character hex digest of its installer as
the first token (the standard `sha256sum` output format works).  An MSI
installation refuses to fall back to an EXE asset and reports `no_installer`
if the release does not publish the MSI package/checksum.

Release notes go in the GitHub release body; they are shown to the user in the
update dialog.

## How to calculate the checksum

On Windows PowerShell:

```powershell
Get-FileHash N13-Download-Manager-Setup.exe -Algorithm SHA256 | Select-Object -ExpandProperty Hash | Out-File N13-Download-Manager-Setup.exe.sha256.txt
```

Or with any standard SHA-256 tool:

```bash
sha256sum N13-Download-Manager-Setup.exe > N13-Download-Manager-Setup.exe.sha256.txt
```

## Configuration

The repository checked by the updater is configured in `config/settings.py`:

```python
update_repo: str = "SOHAYB-N13/n13-download"
auto_update_check: bool = True
```

Users can disable automatic startup checks from **Settings → Updates**.

## Update flow (the ONLY allowed architecture)

```
N13
  -> Check GitHub (api.github.com/repos/{repo}/releases/latest)
  -> Detect newer release
  -> Detect install channel from HKCU\Software\N13\DownloadManagerInstalled
     (InstallChannel=MSI -> .msi asset + .msi.sha256.txt; otherwise .exe)
  -> User chooses Update
  -> Download matching installer to %TEMP%\N13-Updater\<version>-<id>\
  -> Verify SHA-256 against that installer's official release checksum
  -> Write update.ps1 next to the installer (also in %TEMP%\N13-Updater\<id>\)
  -> Launch powershell.exe (detached, -ExecutionPolicy Bypass) with all params,
     including -InstallerType MSI|EXE
  -> PowerShell re-verifies the checksum, writes update.started, then N13
     performs the EXISTING safe shutdown and exits
  -> PowerShell waits for N13 to exit (polls the exact PID, never kills it)
  -> PowerShell runs the NEW installer from TEMP as an in-place upgrade:
       MSI: msiexec.exe /i "<pkg>.msi" /qn /norestart /l*v "<log>" INSTALLFOLDER="<INSTALL_DIR>"
       EXE: <setup>.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /NOCANCEL /DIR="<INSTALL_DIR>"
  -> PowerShell validates exit code (MSI 0/3010/1641 accepted; 1602/1223 logged
     as cancellation; failures map to an explicit stage + Windows Installer log)
  -> PowerShell verifies <InstallDir>\N13.exe exists and its version matches
  -> For MSI, verifies InstallChannel=MSI marker survived the upgrade
  -> PowerShell verifies %LOCALAPPDATA%\N13 still exists (if it existed before)
  -> PowerShell launches the NEW installed N13.exe
  -> PowerShell writes COMPLETE to logs\update.log, cleans %TEMP%\N13-Updater\<id>\
     (best effort) and exits
```

The update does **not** run the uninstaller and does **not** delete or recreate
the user-data directory. Running the matching installer over the existing
installation is the normal channel upgrade path: it replaces application files,
keeps the chosen install directory, and leaves configuration, databases,
downloaded files and saved links untouched. If the update is interrupted, the
installer can simply be run again.

Both the manual button flow and the automatic flow use this exact same path,
and the headless `N13.exe --update-now` flow runs the same implementation.

### Install directory

The install directory is never hard-coded. N13 resolves the real path at
runtime:

- `install_dir()` — parent of the running `sys.executable` when frozen.
- `installed_exe_path()` — the running `N13.exe`; the updater verifies it
  exists before starting.
- The captured `InstallDir` is passed to the new EXE installer with `/DIR=` and
  to Windows Installer as `INSTALLFOLDER=`, so a custom installation path is
  preserved exactly and the default path is never assumed.
- `unins000.exe` is not required for an update; an in-place EXE upgrade only
  needs the installed application and the new installer, while the MSI channel
  is upgraded by Windows Installer using the shared `UpgradeCode`.

### PowerShell updater

- Script: `%TEMP%\N13-Updater\<id>\update.ps1`
- It is embedded in `core/updater.py` (module constant `POWERSHELL_UPDATER`).
- It is the ONLY component that runs the installer after N13 shuts down. It
  runs entirely from TEMP and does not depend on Python,
  WebView, N13 threads, child processes, or the N13 working directory.
- Every stage is logged to `update.log` in the same TEMP directory and appended
  to `%LOCALAPPDATA%\N13\logs\update.log` (when user data exists). Failure
  details are also written to `logs\update-error.txt`; the last MSI verbose log
  is copied to `logs\msi-install-last.log` on failure.

Required stages logged:

```
UPDATER_START
USER_DATA_PRESERVE
N13_EXIT
INSTALL
INSTALL_VERIFY
USER_DATA_PRESERVE
RESTART
CLEANUP
```

Any failure aborts immediately with the exact stage and exit code; the updater
never reports success unless the new N13.exe version matches the release.
`USER_DATA_PRESERVE` records the user-data directory before and after the
install and fails if it disappeared. The script contains no command that
removes `%LOCALAPPDATA%\N13`.

### Checksum policy

Verification is mandatory. If the release publishes a SHA-256 asset it is
downloaded and compared; a mismatch stops the update and deletes the invalid
installer. If the release has no checksum metadata the updater does NOT invent
one — it reports the verification data as unavailable and refuses to install
(the project's release policy).

### User data

`%LOCALAPPDATA%\N13` is never deleted or recreated by the update flow. Both
Inno Setup and Windows Installer write only installation files (and the MSI
channel marker), so configuration, databases, logs, saved links and downloaded
files survive every update. Only updater log files are appended under
`%LOCALAPPDATA%\N13\logs`. Nothing outside the captured installation directory
and those log files is modified.

A regression test (`tests/test_updater_unit.py::test_updater_never_deletes_user_data`)
fails if the embedded updater ever regains a user-data deletion step.

## Safety guarantees

- No file inside the installation directory is modified directly by N13.
- The new installer is the only component that replaces application files; it
  runs as an in-place Inno Setup upgrade or Windows Installer MSI major upgrade
  into the captured `InstallDir`.
- The updater script and installer live outside the installation directory.
- Checksum verification is mandatory; a mismatched installer is discarded.
- User data is never deleted; an explicit before/after check runs.
- Active downloads are paused and persisted before shutdown so they remain
  resumable after the update.
- Failed checks/downloads time out and leave the current installation intact.
- An interrupted update can be retried by running the installer again; the
  user-data directory is untouched either way.

## Files involved

- `core/version.py` — version constant and semantic-version helpers
- `core/updater.py` — release discovery, download, verification, the embedded
  `update.ps1`, and the updater launch
- `ui/api.py` — bridge methods exposed to the JavaScript UI
- `ui/frontend/js/api.js` — JS bridge wrappers
- `ui/frontend/js/app.js` — update panel, dialog, and startup check
- `ui/frontend/js/i18n.js` — English / Persian update strings
- `ui/frontend/css/main.css` — update panel styles
- `build/generate_version_files.py` — syncs version files at build time
- `docs/UPDATE_SYSTEM.md` — this document
