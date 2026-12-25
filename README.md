<div align="center">

<img src="assets/icons/icon-256.png" width="96" height="96" alt="N13 Download Manager" />

# N13 Download Manager

**Downloads, under control.**

A local-first download manager for **Windows and Android**. Resume interrupted transfers,
manage large queues, and keep downloads organized — without an account or cloud service.

[![Windows 1.5.9](https://img.shields.io/badge/Windows-1.5.9-2563eb?style=flat-square&logo=windows&logoColor=white)](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.9)
[![Android 1.2.0](https://img.shields.io/badge/Android-1.2.0-16a34a?style=flat-square&logo=android&logoColor=white)](https://github.com/SOHAYB-N13/n13-download/releases/tag/android-v1.2.0)
[![MIT License](https://img.shields.io/badge/license-MIT-64748b?style=flat-square)](LICENSE)

[![Download for Windows — EXE](https://img.shields.io/badge/Download%20for%20Windows-EXE-2563eb?style=for-the-badge&logo=windows&logoColor=white)](https://github.com/SOHAYB-N13/n13-download/releases/download/v1.5.9/N13-Download-Manager-Setup.exe)
[![Windows MSI installer](https://img.shields.io/badge/Windows-MSI-0f766e?style=for-the-badge&logo=windows&logoColor=white)](https://github.com/SOHAYB-N13/n13-download/releases/download/v1.5.9/N13-Download-Manager-Setup.msi)
[![Download for Android](https://img.shields.io/badge/Download%20for%20Android-APK-16a34a?style=for-the-badge&logo=android&logoColor=white)](https://github.com/SOHAYB-N13/n13-download/releases/download/android-v1.2.0/N13-Download-Manager-Android-v1.2.0-release.apk)

<sub>Windows x64 · Android · MIT License</sub>

**Windows v1.5.9** and **Android v1.2.0** are the currently published releases. **v1.6.0 is upcoming and unreleased:** no v1.6.0 download is available, and installer acceptance is still pending. [Release notes →](RELEASE_NOTES.md)

[Preview](#preview) · [What's new](#whats-new-in-160) · [Features](#key-features) · [Downloads](#downloads) · [Quick start](#quick-start) · [Documentation](#documentation)

</div>

## Preview

A two-minute cinematic introduction to N13 Download Manager for Windows and Android.

<div align="center">

<a href="https://sohayb-n13.github.io/n13-download/film.html?play=1">
  <img src="assets/video/n13-film-120s-thumbnail.jpg" alt="Watch the N13 Download Manager two-minute film" width="100%">
</a>

[**▶︎ Watch the film**](https://sohayb-n13.github.io/n13-download/film.html?play=1) &nbsp;·&nbsp; [**Download 720p MP4**](assets/video/N13_Download_Manager_Cinematic_120s_English_720p_h264.mp4) <sub>(13.4 MB)</sub>

<sub><b>2 minutes</b> · 1080p master · 720p web · English voice-over &amp; captions · Windows &amp; Android</sub>

<sub>[1080p master](assets/video/N13_Download_Manager_Cinematic_120s_English_1080p.mp4) · [English script](assets/video/N13_Download_Manager_Cinematic_120s_English_Script.md)</sub>

</div>

## What's new in 1.6.0

**Upcoming and unreleased.** Version 1.6.0 is in release-candidate preparation; the downloads in this README remain the published **v1.5.9** and **v1.2.0** releases. Installation, upgrade, and uninstall acceptance is still pending.

- **Multi-Internet Boost (Windows-only):** optionally combine up to two eligible independent network paths, with manual per-download selection and an optional automatic mode (disabled by default).
- **Modular Windows engine:** the download engine is split into responsibility-based modules under `core/download_engine/`, while `core.download` remains a backward-compatible facade for existing imports and controller signatures.
- **Reliability and security:** hardened redirect and cookie handling, proxy/IPv6/VPN-aware path binding, configuration-aware path-session caching, lifecycle and scheduler fixes, and additive schema v6 storage for per-download Boost choice with existing data kept compatible.
- **Localization:** the new Boost strings are present in all 62 Windows locales (1,142 keys each).

## Key features

N13 is built for downloads that do not go perfectly on the first try. Both apps are local-first and account-free, with persistent queues, priorities, retries, bandwidth controls, and recoverable transfers.

### Windows desktop

- **Resilient download engine.** Probe files before starting, use Smart adaptive connections or manual control up to 64 connections, resume with HTTP ranges, back off safely on errors, and respect server `429` / `Retry-After` cooldowns. Finished files are checked by size and optional MD5 or SHA-256 before publication.
- **Multi-Internet Boost (upcoming in 1.6.0).** When two eligible independent paths are available, choose Boost for one download or enable optional automatic Boost in Settings (disabled by default). Metered/mobile connections are withheld from automatic Boost unless explicitly allowed, and manual prompts include a mobile-data warning when a metered path is detected. Boost verifies per-interface DNS, route, and TCP reachability without changing Windows routes, metrics, or DNS; it falls back to a standard connection when unusable, and is disabled by configured proxies or active VPN/tunnel adapters.
- **Queue and bandwidth.** Persistent priority queue with custom ordering, pause everything / pause queue / per-download controls, global and per-download speed limits, and a night-time cap for scheduled transfers. Queue state and interrupted work recover after restart.
- **Organization and automation.** Groups with their own folder, concurrency limit, schedule window, and completion action; automatic categories and rules; weekly scheduler; batch downloads from text/CSV/JSON lists, numbered patterns, and regex scans; optional clipboard monitoring, auto-shutdown, and update checks with SHA-256 verification.
- **Browser integration.** Chrome extension actions for links, pages, and selected links; a `dldm://` handler and token-protected loopback relay deliver links to the running instance; extension installation and repair are built into the app.
- **Desktop workspace.** Dashboard, Downloads, Queue, History, Batch, Browser, Logs, and Settings in a WebView GUI, plus terminal/CLI access and a system tray. Includes eight themes, keyboard navigation, screen-reader-aware interaction, and 62 complete interface locales (1,142 keys each) with RTL support.

### Android

- Share links from any app, paste them into **Add Download**, or import a batch; a foreground service keeps downloads running when the UI is closed.
- Persistent queue and history, categories, priorities, per-task speed caps, duplicate policies, pause/resume/retry, notifications, and an in-app update check.
- Fresh installs save to the public **Downloads** folder through MediaStore; existing installs keep their configured destination (subfolder, SAF document tree, or app storage).
- Eight coordinated themes plus a **System** option, and a searchable 62-locale language selector with native names and RTL/LTR support.

## Downloads

The currently published releases are **Windows v1.5.9** and **Android v1.2.0**. **v1.6.0 is unreleased** and not available for download.

| Platform | Published release | Download |
| --- | --- | --- |
| Windows | [v1.5.9](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.9) | [**Setup.exe**](https://github.com/SOHAYB-N13/n13-download/releases/download/v1.5.9/N13-Download-Manager-Setup.exe) (26.3 MB, recommended) · [**Setup.msi**](https://github.com/SOHAYB-N13/n13-download/releases/download/v1.5.9/N13-Download-Manager-Setup.msi) (27.0 MB) |
| Android | [v1.2.0](https://github.com/SOHAYB-N13/n13-download/releases/tag/android-v1.2.0) (versionCode 9) | [**N13-Download-Manager-Android-v1.2.0-release.apk**](https://github.com/SOHAYB-N13/n13-download/releases/download/android-v1.2.0/N13-Download-Manager-Android-v1.2.0-release.apk) (3.6 MB) |

For ordinary Windows users, **Setup.exe** is the recommended installer: per-user by default, with an optional all-users mode. The MSI is the alternative per-user x64 package for managed deployments. Install only one format at a time; both preserve `%LOCALAPPDATA%\N13`, and switching formats requires uninstalling the first. See [Packaging and installation](PACKAGING.md#msi-installer) for MSI details.

<details>
<summary><b>SHA-256 checksums</b></summary>

**Windows installer**

```text
27c66b3c11c86ee46a5ae3c27a0096b973585dc613f495c8f28421bca7aaa80f  N13-Download-Manager-Setup.exe
3b0dc2f4cd5e056a2d7652de47189441c4d19f32f145766056c0ed73e3dc4f38  N13-Download-Manager-Setup.msi
```

Per-file checksum files are also published as
[`N13-Download-Manager-Setup.exe.sha256.txt`](https://github.com/SOHAYB-N13/n13-download/releases/download/v1.5.9/N13-Download-Manager-Setup.exe.sha256.txt)
and [`N13-Download-Manager-Setup.msi.sha256.txt`](https://github.com/SOHAYB-N13/n13-download/releases/download/v1.5.9/N13-Download-Manager-Setup.msi.sha256.txt).

**Android APK**

```text
1dd2c82a1fc0c1c01a5bb9b025dc6b652b8251a0129bdb4b9506df41cda617d8
```

The APK is signed with the project's permanent release key and upgrades in place from v1.1.3 onward. See the [Android v1.2.0 release notes](https://github.com/SOHAYB-N13/n13-download/releases/tag/android-v1.2.0) and [Android signing](android/SIGNING.md).

</details>

## Quick start

### Windows

1. Download **Setup.exe** (or **Setup.msi** for managed deployments) from [Downloads](#downloads) and run it.
2. Launch **N13**, paste a URL into **New download**, review the probe result and options, then start the transfer.
3. Use **Downloads** and **Queue** to pause, resume, retry, or reorder transfers; **History** and **Logs** keep records.

### Android

1. Download the signed APK from [Downloads](#downloads) on your device and allow installation when prompted.
2. Open N13, paste or share a link, or import a batch, then manage transfers in **Downloads**, **Batch**, **History**, and **Settings**.

## System requirements

| | Windows desktop | Android |
| --- | --- | --- |
| OS | Windows 10 version 1809 (build 17763) or later, or Windows 11, x64 | Android 8.0 (API 26) or newer |
| Runtime | Bundled; no Python required | Bundled |
| Extra | Microsoft Edge WebView2 for the GUI | Sideloaded via GitHub Releases |
| Notes | x64 only; ARM64 Windows is unsupported and Windows 11 ARM emulation is untested | Upgrades in place from v1.1.3 onward |

## Build from source

Running from source requires Python 3.10+.

```powershell
git clone https://github.com/SOHAYB-N13/n13-download.git
cd n13-download
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

python d.py --gui     # graphical interface
python d.py           # terminal interface
python d.py "https://example.com/file.zip"  # one-shot download
```

For Windows release packaging, Android release signing, and Android localization regeneration, use the guides under [Documentation](#documentation). Run `python d.py --help` for CLI options. For local browser-extension development, use `python d.py --create-extension` and `python d.py --register`, and keep `extension/` and `chrome_extension/` in sync. The Windows app can install or repair the Chrome extension from its Browser page.

## Documentation

- [Release notes](RELEASE_NOTES.md)
- [Windows packaging and installation](PACKAGING.md)
- [Update system](docs/UPDATE_SYSTEM.md)
- [Queue design](docs/QUEUE.md)
- [Download projects and groups](docs/PROJECTS.md)
- [Auto-shutdown](docs/AUTO_SHUTDOWN.md)
- [Security policy](SECURITY.md)
- [Android release signing](android/SIGNING.md)
- [Android localization report](android/tools/localization-report.md)

## Known limitations

- **Windows is the only supported desktop platform.** There are no macOS or Linux builds.
- **Windows binaries are unsigned.** SmartScreen may show a warning; verify published installers with the SHA-256 hashes above.
- **Transfer performance is server-dependent.** Parallel connections and range resume require server support. N13 does not guarantee a particular download speed.
- **Multi-Internet Boost is limited.** It supports at most two paths on Windows and does not guarantee higher throughput, deduplicate upstream NAT bandwidth, or provide external uplink aggregation. It is disabled by configured proxies or detected active VPN/tunnel adapters; VPN and virtual-adapter detection is heuristic and not universal.
- **Android is sideloaded.** It is distributed through GitHub Releases, not an app store; builds from v1.1.3 onward share the release key and upgrade in place.
- **Android localization is partial.** All 62 locales are selectable, but 304 of 376 strings (80.9%) reuse Windows catalogs and 72 Android-specific or plural-incompatible strings remain English. Persian is complete; see the [Android localization report](android/tools/localization-report.md).
- **Windows translations are machine-assisted.** All 62 locales contain the complete 1,142-key vocabulary, but native-speaker review is still recommended.

## Contributing

Issues and pull requests are welcome. Include reproduction steps and relevant log lines in bug reports. Before opening a pull request, run:

```bash
python -m pytest tests/ -q
node --test tests/frontend/*.mjs tests/extension/*.mjs
```

Report security vulnerabilities privately as described in [SECURITY.md](SECURITY.md). Keep `extension/` and `chrome_extension/` in sync when changing browser-extension code.

## License

MIT © 2026 SOHAYB N13. See [LICENSE](LICENSE).
