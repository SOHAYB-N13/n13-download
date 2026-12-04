<div align="center">

<img src="assets/icons/icon-256.png" width="96" height="96" alt="N13 Download Manager" />

# N13 Download Manager

**Downloads, under control.**

A multi-threaded download manager for **Windows and Android** — with a real queue,
resume, schedules, batch downloads, checksum verification and browser integration.

[![Windows 1.5.5](https://img.shields.io/badge/Windows-1.5.5-2563eb?style=flat-square&logo=windows&logoColor=white)](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.5)
[![Android 1.1.5](https://img.shields.io/badge/Android-1.1.5-16a34a?style=flat-square&logo=android&logoColor=white)](https://github.com/SOHAYB-N13/n13-download/releases/tag/android-v1.1.5)
[![Windows 10 1809+](https://img.shields.io/badge/Windows-10%201809%2B%20%7C%2011-0078D6?style=flat-square&logo=windows&logoColor=white)](#system-requirements)
[![MIT License](https://img.shields.io/badge/license-MIT-64748b?style=flat-square)](LICENSE)

</div>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/downloads-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="assets/screenshots/downloads-light.png">
    <img src="assets/screenshots/downloads-dark.png" alt="N13 Download Manager — Downloads workspace with summary cards, filters, scheduled downloads and live transfer rows" width="100%">
  </picture>
</p>

<p align="center"><sub>The Downloads workspace: summary cards, state filters, scheduled transfers and per-download progress.</sub></p>

## Download

| Platform | Latest release | File | Requirements |
| --- | --- | --- | --- |
| **Windows** | [v1.5.5](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.5) | [**N13-Download-Manager-Setup.exe**](https://github.com/SOHAYB-N13/n13-download/releases/latest/download/N13-Download-Manager-Setup.exe) · 25.1 MB | Windows 10 1809+ or Windows 11, x64 |
| **Android** | [v1.1.5](https://github.com/SOHAYB-N13/n13-download/releases/tag/android-v1.1.5) | [**N13-Download-Manager-Android-v1.1.5-release.apk**](https://github.com/SOHAYB-N13/n13-download/releases/download/android-v1.1.5/N13-Download-Manager-Android-v1.1.5-release.apk) · 2.6 MB | Android 8.0 (API 26)+ |

**Windows installer SHA-256**

```text
5519fb94fdd509f15478f397c6f12495a2a0ad593978dd7aafce38ad58b1b38f
```

The checksum is also published as
[`N13-Download-Manager-Setup.exe.sha256.txt`](https://github.com/SOHAYB-N13/n13-download/releases/latest/download/N13-Download-Manager-Setup.exe.sha256.txt).
The Android APK is signed with the project's release key. See the
[Android release notes](https://github.com/SOHAYB-N13/n13-download/releases/tag/android-v1.1.5) for upgrade notes
from older builds.

## What it is

N13 takes a link — pasted, sent from a browser, shared from Android, read from a URL list — and
runs it through a persistent queue with priorities, retries, bandwidth limits, categories,
groups and a scheduler. Transfers are split into ranged parts when the server supports them,
written to resumable part files, merged when complete, and verified by size and an optional
MD5 or SHA-256 checksum.

The desktop application is Python with a WebView GUI, a Rich terminal interface, a tray icon
and a Chrome extension. The Android application is Kotlin + Jetpack Compose with a foreground
download service. Both share the same product model: one queue, honest states, and downloads
that can be paused, resumed and recovered.

## Features

**Transfers**

- Multi-part, multi-connection downloads — up to **64 connections** per download in manual mode.
- **Smart connection mode** adapts the connection count to file size and range support
  (default ceiling: 8), or use fixed manual threads.
- Resume interrupted transfers from `.part` + `.dlstate` files when the server supports range requests.
- Retries with exponential backoff, jitter and a delay cap; probe the URL for name, size,
  content type and range support before starting.
- Verify finished files by size and by **MD5** or **SHA-256**.
- Optional cookies from a raw header, `cookies.txt` or a browser profile; proxy, HTTP basic auth
  and bearer-token support.

**Queue and control**

- One queue with priorities, drag-and-drop ordering, multi-select actions, retry and remove.
- Separate **Pause everything**, **Pause queue** and per-download pause actions.
- Queue position reports the order downloads will actually start in.
- Paused downloads stay paused after a restart; interrupted downloads are validated and
  recovered, then resume from the last confirmed byte.
- Global bandwidth cap and per-download speed limits.

**Organization and automation**

- **Groups** with their own folder, concurrency limit, time window and completion action.
- **Categories** that route files by extension or content type, with per-category folder overrides.
- **Rules** matched on URL, filename, MIME type and size to set category, folder, priority and
  connection mode.
- **Scheduler** with start/stop times, selected weekdays and a night-time speed cap.
- **Batch downloads** from pasted lists, CSV/JSON/TXT files, numbered patterns (`file*.zip`) or regex scans.
- Opt-in clipboard monitoring, auto-shutdown when the queue finishes, and update checks against
  GitHub Releases with SHA-256 verification.

**Browser integration**

- Chrome extension with **Download with N13**, **Download page** and **Download selected links**.
- Per-user `dldm://` protocol handler and a token-protected loopback relay, so links reach the
  running instance instead of starting a second copy.
- Extension creation and repair from the application, plus an optional one-click installer.

**Interface and platform**

- Frameless GUI with Dashboard, Downloads, Queue, History, Batch, Browser, Logs and Settings.
- Eight application themes: Obsidian, Crimson, Midnight, Evergreen, Noir, Titanium, Arctic and Ivory, with grouped preview cards, instant switching and a saved selection.
- Rich terminal interface, one-shot CLI downloads and a Windows system tray.
- 62 selectable locales, including full RTL layout on desktop and Android.
- Keyboard navigation and screen-reader-aware list rows.

**Android**

- Share a link from any app or paste it into **Add Download**.
- Foreground download service keeps the queue running when the UI is gone.
- Save through MediaStore to `Downloads/N13-Download/`, a SAF document tree, or app-private storage.
- Categories, history, task details, priorities, per-task speed caps, duplicate policy and
  pause/resume/retry, with optional notifications and an in-app update check.

## A closer look

| Dashboard | Batch download |
| --- | --- |
| <img src="assets/screenshots/dashboard-dark.png" alt="Dashboard with download, speed, network and storage summaries" width="100%"> | <img src="assets/screenshots/batch-dark.png" alt="Batch download screen with URL list and pattern scan tabs" width="100%"> |

## Quick start

### Windows

1. Download **`N13-Download-Manager-Setup.exe`** and run it.
2. The installer registers the `dldm://` protocol for the current user. If Microsoft Edge
   WebView2 is missing, it offers the official download page.
3. Launch **N13** from the Start menu.
4. Paste a URL into **New download**. N13 probes the file and shows its name, size and category.
   Choose a folder, connection mode, thread count and an optional checksum, then start it.
5. Use **Downloads** or **Queue** to pause, resume, retry, prioritise and reorder. **History**
   keeps the completed and failed records; **Logs** shows what the application did.

The installer and uninstaller keep your data in `%LOCALAPPDATA%\N13`.

### Android

1. Download the APK on your device.
2. Allow installation from your browser or file manager when prompted.
3. Open N13 and either paste a link or share one to N13 from another app.

Android 8.0 or newer is required. The APK is distributed through GitHub Releases, not a store.

## System requirements

| | Windows desktop | Android |
| --- | --- | --- |
| OS | Windows 10 version 1809 (build 17763) or later, or Windows 11 — **x64** | Android 8.0 (API 26) or newer |
| Runtime | Bundled — no Python needed | Bundled |
| Extra | Microsoft Edge WebView2 for the GUI (preinstalled on Windows 11 and most updated Windows 10 systems) | — |
| Notes | ARM64 Windows is not a supported target. Windows 11 on ARM may run the x64 build under emulation, but this is untested. | — |

## Run from source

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
| `-t, --threads <n>` | Connections per download (1–64) |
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
| Windows desktop | **Stable** — v1.5.5 |
| Android | **Active** — v1.1.5, signed release APK |

### Known limitations

- **Windows is the only supported desktop platform.** There are no macOS or Linux builds.
- **Speed and resume depend on the server.** Parallel connections and resuming require HTTP
  range support; N13 does not promise a particular transfer speed.
- **The GUI needs WebView2.** Without it, the desktop GUI reports the missing runtime instead of
  failing silently.
- **Android is sideloaded.** Builds from v1.1.3 onward share a release key and upgrade in place.
  The old v1.0.0 debug-signed build must be uninstalled first.
- **Interface translation is machine-assisted.** All 62 selectable locales carry the full 1,125-key vocabulary, but none has been reviewed by native speakers yet. See [I18N_STATUS.md](I18N_STATUS.md) for coverage and the native-review note.

## Documentation

- [Packaging and release guide](PACKAGING.md)
- [Queue design](docs/QUEUE.md) · [Groups and projects](docs/PROJECTS.md)
- [Auto-shutdown](docs/AUTO_SHUTDOWN.md) · [Update system](docs/UPDATE_SYSTEM.md)
- [Android signing](android/SIGNING.md) · [Security policy](SECURITY.md)

## Contributing

Issues and pull requests are welcome. For a bug report, include reproduction steps and the
relevant log lines. Before opening a pull request, run the suites that cover your change:

```bash
python -m pytest tests/ -q
node --test tests/frontend/*.mjs tests/extension/*.mjs
```

If you change the browser extension, keep `extension/` and `chrome_extension/` in sync.
Security issues should be reported privately — see [SECURITY.md](SECURITY.md).

## License

MIT © 2026 SOHAYB N13 — see [LICENSE](LICENSE).

---

<div dir="rtl" align="right">

## خلاصه فارسی

**N13 Download Manager** یک مدیر دانلود چندنخی برای ویندوز و اندروید است: صف واقعی، ادامه دانلود،
زمان‌بندی، دانلود گروهی، بررسی checksum، گروه‌ها و دسته‌بندی‌ها، آیکون system tray و اتصال به Chrome.

- **ویندوز:** [نصب‌کننده نسخه 1.5.5](https://github.com/SOHAYB-N13/n13-download/releases/latest/download/N13-Download-Manager-Setup.exe)
- **اندروید:** [APK نسخه 1.1.5](https://github.com/SOHAYB-N13/n13-download/releases/download/android-v1.1.5/N13-Download-Manager-Android-v1.1.5-release.apk)
- **انتشارها:** [GitHub Releases](https://github.com/SOHAYB-N13/n13-download/releases)
- **مستندات:** [PACKAGING.md](PACKAGING.md) · [docs/QUEUE.md](docs/QUEUE.md) · [SECURITY.md](SECURITY.md)

</div>
