<div align="center">

<img src="assets/icons/icon-256.png" width="96" height="96" alt="N13 Download Manager" />

# N13 Download Manager

**Downloads, under control.**

A multi-threaded download manager for **Windows and Android** with a persistent queue,
resume, schedules, batch downloads, checksum verification and browser integration.

[![Windows 1.5.6](https://img.shields.io/badge/Windows-1.5.6-2563eb?style=flat-square&logo=windows&logoColor=white)](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.6)
[![Android 1.2.0](https://img.shields.io/badge/Android-1.2.0-16a34a?style=flat-square&logo=android&logoColor=white)](https://github.com/SOHAYB-N13/n13-download/releases/tag/android-v1.2.0)
[![MIT License](https://img.shields.io/badge/license-MIT-64748b?style=flat-square)](LICENSE)

</div>

## Screenshots

| Windows desktop | Android |
| --- | --- |
| <img src="assets/screenshots/windows-v1.5.6-downloads.png" alt="Windows Downloads workspace in Crimson with summary cards, scheduled downloads and live transfer rows" width="600"><br><sub><b>Downloads</b> - Windows, Crimson theme</sub> | <img src="assets/screenshots/android/downloads-english.jpg" alt="Android Downloads screen in English with the Crimson theme" width="240"><br><sub><b>Downloads</b> - Android, Crimson theme</sub> |
| <img src="assets/screenshots/windows-v1.5.6-batch.png" alt="Windows Batch download screen with URL list and Pattern scan tabs" width="600"><br><sub><b>Batch</b> - Windows, Crimson theme</sub> | <img src="assets/screenshots/android/batch-english.jpg" alt="Android Batch screen in English with URL list and pattern tabs" width="240"><br><sub><b>Batch</b> - Android</sub> |
| <img src="assets/screenshots/windows-v1.5.6-history.png" alt="Windows History screen with completed and failed downloads, categories and row actions" width="600"><br><sub><b>History</b> - Windows, Crimson theme</sub> | <img src="assets/screenshots/android/history-english.jpg" alt="Android History screen in English" width="240"><br><sub><b>History</b> - Android</sub> |

Windows screenshots are fresh 1440×900 captures of the v1.5.6 interface in the
Crimson and Arctic themes with representative demo data. Android screenshots
are real captures from the signed v1.2.0 build on a Redmi 8 running Android 10;
they were cropped only to remove the system status and navigation bars.

<details>
<summary><b>More Windows views</b></summary>

| Dashboard | Queue |
| --- | --- |
| <img src="assets/screenshots/windows-v1.5.6-dashboard.png" alt="Windows Dashboard with download, live speed and network, storage, current downloads and recent activity" width="420"> | <img src="assets/screenshots/windows-v1.5.6-queue.png" alt="Windows Queue with running downloads, a priority-ordered waiting list and resource suggestions" width="420"> |
| Downloads — Arctic light | Settings |
| <img src="assets/screenshots/windows-v1.5.6-downloads-light.png" alt="Windows Downloads workspace in the Arctic light theme" width="420"> | <img src="assets/screenshots/windows-v1.5.6-settings.png" alt="Windows Settings showing the eight Obsidian, Crimson, Midnight, Evergreen, Noir, Titanium, Arctic and Ivory themes" width="420"> |

</details>

## Download

| Platform | Latest release | File | Requirements |
| --- | --- | --- | --- |
| **Windows** | [v1.5.6](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.6) | [**N13-Download-Manager-Setup.exe**](https://github.com/SOHAYB-N13/n13-download/releases/latest/download/N13-Download-Manager-Setup.exe) - 26.2 MB<br>[**N13-Download-Manager-Setup.msi**](https://github.com/SOHAYB-N13/n13-download/releases/latest/download/N13-Download-Manager-Setup.msi) - 27.0 MB | Windows 10 1809+ or Windows 11, x64 |
| **Android** | [v1.2.0](https://github.com/SOHAYB-N13/n13-download/releases/tag/android-v1.2.0) (versionCode 9) | [**N13-Download-Manager-Android-v1.2.0-release.apk**](https://github.com/SOHAYB-N13/n13-download/releases/download/android-v1.2.0/N13-Download-Manager-Android-v1.2.0-release.apk) - 3.6 MB | Android 8.0 (API 26) or newer |

<details>
<summary><b>SHA-256 checksums</b></summary>

**Windows installer**

```text
18b6c0e268bbfbdce0ac47b612e374649cf7b3532ed0b33ed340a9bcc553ebb7  N13-Download-Manager-Setup.exe
65ec82116e4b0c19bdf49bf5753f068ad4ea63defd237e9af700c838eb4fe6bd  N13-Download-Manager-Setup.msi
```

Per-file checksums are also published as
[`N13-Download-Manager-Setup.exe.sha256.txt`](https://github.com/SOHAYB-N13/n13-download/releases/latest/download/N13-Download-Manager-Setup.exe.sha256.txt),
[`N13-Download-Manager-Setup.msi.sha256.txt`](https://github.com/SOHAYB-N13/n13-download/releases/latest/download/N13-Download-Manager-Setup.msi.sha256.txt)
and the combined
[`SHA256SUMS.txt`](https://github.com/SOHAYB-N13/n13-download/releases/latest/download/SHA256SUMS.txt).

The EXE is the default per-user installer (with an optional all-users mode).
The MSI is a genuine per-user x64 Windows Installer package for managed
deployments. Install only one format at a time; both preserve
`%LOCALAPPDATA%\N13` user data. MSI instructions are in
[Packaging & installation](PACKAGING.md#msi-installer).

**Android APK**

```text
1dd2c82a1fc0c1c01a5bb9b025dc6b652b8251a0129bdb4b9506df41cda617d8
```

The APK is signed with the project's permanent release key and upgrades in place.
See the [Android release notes](https://github.com/SOHAYB-N13/n13-download/releases/tag/android-v1.2.0)
and [Android signing](android/SIGNING.md).

</details>

## Features

N13 turns a link into a managed download. Paste it, share it from Android, send it from the
browser extension, or import a URL list. N13 probes the file, splits it into ranged parts when
the server supports it, writes resumable part files, merges them on completion, and verifies
the result by size and an optional MD5 or SHA-256 checksum.

The Windows app is Python with a WebView GUI, terminal interface and tray icon. The Android app
is Kotlin and Jetpack Compose with a foreground download service. Both share the same queue
model: priorities, retries, bandwidth limits and recoverable transfers.

**Transfers**

- Multi-part, multi-connection downloads with up to **64 connections** per download in manual mode.
- **Smart connection mode** adapts the connection count to the file and server; manual mode uses
  fixed threads.
- Resume from part files when the server supports range requests, with retries, exponential
  backoff, jitter and a delay cap.
- Probe a URL for name, size, content type and range support before starting.
- Verify finished files by size and by **MD5** or **SHA-256**.
- Pause or cancel during the final merge without publishing a partial file; parts remain for resume.

**Queue and limits**

- One persistent queue with priorities, ordering, retry and remove actions.
- Separate **Pause everything**, **Pause queue** and per-download pause controls.
- Queue positions reflect the order downloads will actually start in.
- Paused downloads stay paused after a restart; interrupted downloads are recovered.
- Global bandwidth cap and per-download speed limits.

**Organization and automation**

- **Groups** with their own folder, concurrency limit, time window and completion action.
- **Categories** that route files by extension or content type, with per-category folder overrides.
- **Rules** matched on URL, filename, MIME type and size to set category, folder, priority and
  connection mode.
- **Scheduler** with start/stop times, selected weekdays and a night-time speed cap.
- **Batch downloads** from pasted lists, CSV/JSON/TXT files, numbered patterns (`file*.zip`) or
  regex scans.
- Optional clipboard monitoring, auto-shutdown when the queue finishes, and update checks against
  GitHub Releases with SHA-256 verification.

**Browser integration**

- Chrome extension with **Download with N13**, **Download page** and **Download selected links**.
- A per-user `dldm://` protocol handler and a token-protected loopback relay, so links reach the
  running instance instead of starting a second copy.
- Extension creation and repair from the application, plus an optional one-click installer.

**Windows interface**

- Frameless GUI with Dashboard, Downloads, Queue, History, Batch, Browser, Logs and Settings.
- Eight themes: **Obsidian, Crimson, Midnight, Evergreen, Noir, Titanium, Arctic and Ivory**, with
  preview cards, instant switching and a saved selection.
- Rich terminal interface, one-shot CLI downloads and a system tray icon.
- 62 selectable locales with native names and RTL layout support.
- Keyboard navigation and screen-reader-aware list rows.

## Android

- Share a link from any app, paste it into **Add Download**, or import a batch.
- A foreground download service keeps the queue running when the UI is gone.
- Fresh installs save to the public **Downloads** folder through MediaStore. Existing users keep
  their configured destination, including a sub-folder, a SAF document tree, or app storage.
- Queue, history, task details, categories, priorities, per-task speed caps, duplicate policies,
  pause/resume/retry, notifications and an in-app update check.
- **Open Folder** uses document URIs, so it does not crash with `file://` URI exposure.
- Eight Windows palettes plus a **System** option, with a preview-based theme picker.
- Searchable 62-locale language selector with native names and RTL/LTR support.
- v1.2.0 fixes MIUI and Android 10 force-dark inverting near-black text on the light themes.

> **Localization status:** Android exposes all 62 locales, but the current build reuses the
> Windows catalogs for **304 of 376 strings (80.9%)**. The remaining **72 Android-only or
> count/plural-incompatible strings are English** and are listed in the
> [localization report](android/tools/localization-report.md). Persian is fully translated
> (376/376 keys). No translations were invented.

## Quick start

### Android

1. Download the signed APK on your device.
2. Allow installation from your browser or file manager when prompted.
3. Open N13 and paste a link, share one to N13, or import a batch.
4. Use **Downloads**, **Batch**, **History** and **Settings** to manage transfers, review
   completed files, and choose a theme or language.

Android 8.0 or newer is required. The APK is distributed through GitHub Releases, not a store.
Builds from v1.1.3 onward share the release key and upgrade in place. The old v1.0.0
debug-signed build must be uninstalled first.

### Windows

1. Download **`N13-Download-Manager-Setup.exe`** and run it.
2. The installer registers the `dldm://` protocol for the current user. If Microsoft Edge
   WebView2 is missing, it offers the official download page.
3. Launch **N13** from the Start menu.
4. Paste a URL into **New download**. N13 probes the file and shows its name, size and category.
   Choose a folder, connection mode, thread count and an optional checksum, then start it.
5. Use **Downloads** or **Queue** to pause, resume, retry, prioritise and reorder. **History**
   keeps completed and failed records; **Logs** shows what the application did.

The installer and uninstaller keep your data in `%LOCALAPPDATA%\N13`.

## System requirements

| | Windows desktop | Android |
| --- | --- | --- |
| OS | Windows 10 version 1809 (build 17763) or later, or Windows 11 - **x64** | Android 8.0 (API 26) or newer |
| Runtime | Bundled - no Python needed | Bundled |
| Extra | Microsoft Edge WebView2 for the GUI (preinstalled on Windows 11 and most updated Windows 10 systems) | - |
| Notes | ARM64 Windows is not a supported target. Windows 11 on ARM may run the x64 build under emulation, but this is untested. | Sideloaded APK; upgrades in place from v1.1.3 onward. |

## Build from source

```bash
git clone https://github.com/SOHAYB-N13/n13-download.git
cd n13-download
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

python d.py --gui     # graphical interface
python d.py           # terminal interface
```

Python 3.10+ is required to run from source. The packaged Windows build bundles its own runtime.

### Android

```bash
cd android
./gradlew :app:assembleRelease
```

Release signing credentials live outside the repository. See [Android signing](android/SIGNING.md)
for the keystore, Gradle properties and verification steps.

### Android localization assets

The Android locales are generated from the read-only Windows catalogs:

```bash
cd android
python tools/import_windows_assets.py
python tools/audit_localization.py
```

The current mapping and remaining English-only strings are listed in
[android/tools/localization-report.md](android/tools/localization-report.md).

### Browser extension

```bash
python d.py --register            # register dldm:// for the current user
python d.py --create-extension    # generate the extension and its token
```

Then open `chrome://extensions`, enable **Developer mode**, choose **Load unpacked**, and select
the generated extension directory.

### Command line

```bash
python d.py "https://example.com/file.zip"
python d.py "https://example.com/file.zip" -t 8 -d "D:/Downloads"
python d.py "https://example.com/file.zip" --checksum "sha256:..."
python d.py --url-file urls.txt
python d.py --update-now
```

| Option | Description |
| --- | --- |
| `-d, --dir <path>` | Download directory |
| `-t, --threads <n>` | Connections per download (1-64) |
| `--checksum <hash>` | Expected MD5 or SHA-256 hash |
| `--url-file <path>` | Read URLs from a file |
| `--register` / `--unregister` | Add or remove the `dldm://` protocol handler |
| `--create-extension` | Generate the browser extension |
| `--gui` | Launch the graphical interface |
| `--update-now` | Check, verify and install the latest update headlessly |

Running `python d.py` with no arguments opens the interactive terminal interface.

## Project status

| Track | Status |
| --- | --- |
| Windows desktop | **Stable** - v1.5.6 |
| Android | **Active** - v1.2.0, signed release APK |

### Known limitations

- **Windows is the only supported desktop platform.** There are no macOS or Linux builds.
- **Speed and resume depend on the server.** Parallel connections and resuming require HTTP
  range support; N13 does not promise a particular transfer speed.
- **The Windows GUI needs WebView2.** Without it, the desktop GUI reports the missing runtime
  instead of failing silently.
- **Android is sideloaded.** Builds from v1.1.3 onward share a release key and upgrade in place.
  The old v1.0.0 debug-signed build must be uninstalled first.
- **Android localization is partially mapped.** The [Android section](#android) documents the
  current coverage and the remaining English-only strings. See also
  [I18N_STATUS.md](I18N_STATUS.md) and the
  [Android localization report](android/tools/localization-report.md).
- **Translations are machine-assisted.** All 62 Windows locales carry the full 1,125-key
  vocabulary, but native-speaker review is still recommended. No translation was invented for
  the Android-only keys.

## Documentation

- [Packaging and release guide](PACKAGING.md)
- [Queue design](docs/QUEUE.md) - [Groups and projects](docs/PROJECTS.md)
- [Auto-shutdown](docs/AUTO_SHUTDOWN.md) - [Update system](docs/UPDATE_SYSTEM.md)
- [Android signing](android/SIGNING.md) - [Security policy](SECURITY.md)
- [Android localization report](android/tools/localization-report.md)

## Contributing

Issues and pull requests are welcome. For a bug report, include reproduction steps and the
relevant log lines. Before opening a pull request, run the suites that cover your change:

```bash
python -m pytest tests/ -q
node --test tests/frontend/*.mjs tests/extension/*.mjs
```

If you change the browser extension, keep `extension/` and `chrome_extension/` in sync.
Security issues should be reported privately - see [SECURITY.md](SECURITY.md).

## License

MIT (c) 2026 SOHAYB N13 - see [LICENSE](LICENSE).
