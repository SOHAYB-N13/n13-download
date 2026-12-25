## v1.6.0 - Multi-Internet Boost, modular engine and hardening

**Released.** Version 1.6.0 is the current Windows release. The repository
download links, sizes and checksums now point to the published v1.6.0 release.
Fresh install, launch, controlled download, settings/history persistence,
uninstall/reinstall and upgrade from v1.5.9 were verified for both the EXE and
MSI per-user installation channels in a clean isolated Windows test account.

### Multi-Internet Boost

- **Manual per-download Boost:** when two eligible independent network paths
  are available, N13 can offer to combine them for a new download. The choice is
  stored with the task so retries and restarts do not ask again. Boost combines
  at most two paths and does not promise a faster download; actual throughput
  depends on the server, the links and network conditions.
- **Optional automatic Boost:** a new Settings option enables Boost
  automatically for eligible new downloads. It is **disabled by default**.
- **Metered and mobile safeguards:** metered or mobile paths are excluded from
  automatic Boost unless explicitly allowed in Settings. When a metered path
  is detected, the manual Boost prompt includes a mobile-data warning.
  RNDIS/USB-tethering and mobile-kind adapters with
  an "Unrestricted" OS cost are treated conservatively as possibly metered
  when the metered status cannot be confirmed.
- **Path verification and fallback:** N13 checks per-interface DNS, route and
  TCP reachability, removes duplicate or unusable paths, and binds sockets to
  the selected path without changing Windows routes, metrics, DNS or any other
  system networking configuration. If one path fails or stalls, remaining
  ranges continue on the other; if Boost cannot be prepared or verified—or the
  server lacks the required range support—the download falls back to the
  standard connection path.
- **Proxy, VPN and virtual-adapter handling:** a configured proxy disables
  Boost. Boost excludes adapters identified as virtual, VPN or tunnel
  interfaces and fails closed when an active VPN/tunnel adapter is detected so
  it cannot bypass the VPN. This adapter detection is heuristic and is not a
  universal VPN-detection system.
- **IPv4 and IPv6 path binding:** bound path sessions use the matching address
  family and interface index, including Windows `IPV6_UNICAST_IF` for IPv6,
  and invalidate path sessions when configuration changes.

### Download engine architecture and hardening

- **Modular engine with backward-compatible imports:** `core/download.py` is
  now a compatibility facade over responsibility-based modules under
  `core/download_engine/` (controller, transfers, single-stream, resume,
  integrity, response, retry, network, reporting, constants and types). The
  historical public `core.download` import surface and controller signatures
  remain compatible.
- **Redirect and cookie security:** private-address blocking is re-checked on
  every redirect hop. User-configured raw cookie headers and authentication are
  preserved only for same-origin hops and are not forwarded to unrelated
  redirect destinations or bound path sessions.
- **Session and path cache safety:** path caches fingerprint relevant
  configuration, reject ineligible/VPN paths and invalidate on configuration
  changes. Pooled path sessions are closed with the session manager.
- **Loopback relay reliability:** the authenticated local browser relay drains
  bounded POST request bodies before early error responses, preventing Windows
  socket resets from hiding `401 Unauthorized` responses from clients.
- **Lifecycle reliability:** pause, resume, cancel, retry, shutdown and restart
  preserve resumable state; restarted paused or queued tasks do not start
  unexpectedly, and stale runtime Boost status is cleared when a task is
  retried. Windows cancellation also wakes blocked socket reads more reliably.
- **Scheduler and project gates:** restored tasks respect
  `resume_on_startup=False`, and project scheduling gates only start queued
  work when the gate actually opens.
- **Compatibility:** existing settings, task databases and the published v1.5.9
  installation channels remain compatible. The task database gains an additive
  schema v6 column for per-download Boost choice; legacy rows default to normal
  downloads.
- **Localization:** the new Boost UI strings are present in all 62 Windows
  locales (1,142 keys per locale).

### Validation status

- Full Python suite: **1,797 passed, 2 skipped, 80 subtests passed** (445.28 s,
  exit 0). The skips are the en-US source catalog test and a read-only route
  test that requires two eligible physical adapters on the test host.
- JavaScript frontend/extension suite: **401 passed, 0 failed, 17 suites**.
- Windows localization: **62/62 locales complete, 1,142 keys each**.
- Real installer acceptance in a clean isolated standard Windows user profile:
  **375/375 checks passed** for EXE and MSI independently, covering fresh
  install, launch, version reporting (`1.6.0`), controlled local HTTP download
  with exact SHA-256, settings/database/history persistence across restart,
  uninstall and reinstall, upgrade from the published v1.5.9 EXE and MSI,
  settings/history/download preservation, registrations, shortcuts, and orphan
  process checks. Acceptance covered the default per-user scope; the EXE's
  optional all-users mode was not separately tested.
- Packaged application smoke tests passed for the final official build:
  startup, controlled download with exact SHA-256, database completion, graceful
  shutdown, and packaged updater version reporting.

### Install

- **EXE - `N13-Download-Manager-Setup.exe`, 26,386,509 bytes**
  - SHA-256: `1f576144e64590c722d8cb9e437ee4622d55a70620bcf87a2bc6a57a65978d24`
- **MSI - `N13-Download-Manager-Setup.msi`, 27,140,872 bytes**
  - SHA-256: `86c644839518c1ef0ad8b94a69b65cbdd958792e0cb65aecb9d636d31cdd52f5`
- Per-file checksum files (`N13-Download-Manager-Setup.exe.sha256.txt` and
  `N13-Download-Manager-Setup.msi.sha256.txt`) and `SHA256SUMS.txt` are attached
  to the release.
- Previous release: [v1.5.9](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.9).

## v1.5.9 - MSI automatic-update fix


**MSI automatic updates are fixed. Existing v1.5.8 MSI installations must
install v1.5.9 manually once so they receive the corrected updater.** After
that one-time manual install, future MSI releases can update automatically
through Windows Installer. This release changes only the Windows updater,
release metadata and versioning; Android, the browser extension and UI design
are unchanged.

### Update system fixes

- **Fixed MSI automatic-update installation failure:** an MSI-installed copy
  now downloads the official `N13-Download-Manager-Setup.msi` asset and verifies
  its exact `N13-Download-Manager-Setup.msi.sha256.txt` checksum instead of
  downloading the mutually exclusive EXE setup. Previously the EXE setup
  rejected the cross-channel install silently after N13 had already closed.
- **Correct installer-channel detection:** the updater reads the MSI marker
  (`HKCU\Software\N13\DownloadManagerInstalled`, `InstallChannel=MSI`) and
  selects the MSI asset/checksum for MSI installations or the EXE
  asset/checksum for EXE installations. Exact filename matching prevents
  EXE/MSI checksum mix-ups, and an MSI installation without an MSI asset fails
  safely instead of falling back to the EXE.
- **MSI installation through Windows Installer:** the PowerShell updater waits
  for N13 to exit, runs
  `msiexec.exe /i "<package>.msi" /qn /norestart /l*v "<log>" INSTALLFOLDER="<InstallDir>"`,
  accepts standard success codes, reports cancellation/error codes clearly,
  verifies the new `N13.exe` version and the preserved `InstallChannel=MSI`
  marker, then relaunches N13. The existing EXE updater keeps its Inno Setup
  in-place `/VERYSILENT /DIR=` flow.
- **Improved update reliability and error logging:** checksum validation and
  the updater startup acknowledgement happen before N13 shuts down; a
  permission-denied job-breakaway launch is retried safely; persistent logs
  are appended to `%LOCALAPPDATA%\N13\logs\update.log`, failures write
  `update-error.txt`, and the Windows Installer log is preserved as
  `msi-install-last.log` on failure. User settings, download history, saved
  links and downloaded files remain untouched in `%LOCALAPPDATA%\N13`.
- **One-time manual step for existing v1.5.8 MSI users:** the already-shipped
  v1.5.8 MSI contains the older updater, so it cannot install this fix
  automatically. Download and run the v1.5.9 MSI once (or uninstall v1.5.8
  first); your existing N13 user data is preserved.

### Download engine performance and reliability

- Includes the v1.5.8 engine integrity, reliability and performance work:
  standards-aware entity validation, strict range/completion checks, safer
  resumable state validation and cleanup, trusted-checksum handling that keeps
  final hashes authoritative, cancellation/finalization fixes, a shared warm
  connection pool, peer-aware watchdog slow-shed, and immediate fallback for
  unusable range plans. These improvements are measured and verified, not a
  universal speed claim; default no-checksum Torch transfers remain
  conservatively single-stream.

### Validation

- Full Python test suite: **1,721 passed, 1 skipped, 17 warnings, 80 subtests passed** (556.68 s, exit 0)
- JavaScript frontend/extension suite: **396 passed, 0 failed, 0 skipped**
- Updater/packaging/release-blocker regression tests: **55 passed, 1 warning** (`tests/test_updater_unit.py`, `tests/test_windows_packaging.py`, `tests/test_release_blockers.py`); MSI channel selection, EXE channel regression, missing-MSI fail-closed behavior, and updater launch/error paths are covered.
- Installer acceptance: Fixed-v1.5.8-MS I → v1.5.9 MSI automatic update through the real UI (Check → Download Update → Install Update), manual upgrade from the published v1.5.8 MSI to v1.5.9 MSI, and fixed-v1.5.8-EXE → v1.5.9 EXE automatic update all passed. Clean installs and launches of both v1.5.9 installers passed; old product codes were removed, a single ARP entry remained, N13 relaunched with a healthy `/health` response, and sentinel settings, history, saved links and downloaded files remained intact. Tests used an isolated temporary Windows account; the real user profile was untouched.
- Both installers are unsigned; Windows SmartScreen may show a warning. The
  EXE remains the default per-user/all-users installer; the MSI is per-user x64
  only. Both preserve `%LOCALAPPDATA%\N13` user data and are mutually exclusive
  installation channels.

### Install

- **EXE - `N13-Download-Manager-Setup.exe`, 26,295,022 bytes**
  - SHA-256: `27c66b3c11c86ee46a5ae3c27a0096b973585dc613f495c8f28421bca7aaa80f`
- **MSI - `N13-Download-Manager-Setup.msi`, 27,046,664 bytes**
  - SHA-256: `3b0dc2f4cd5e056a2d7652de47189441c4d19f32f145766056c0ed73e3dc4f38`
- Per-file checksum files (`N13-Download-Manager-Setup.exe.sha256.txt` and
  `N13-Download-Manager-Setup.msi.sha256.txt`) are attached to the release.
- Previous release: [v1.5.8](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.8).

## v1.5.8 - Engine integrity, reliability and performance recovery

This Windows release hardens resumable ranged downloads and recovers the
connection and watchdog overhead exposed during real-WAN validation. It
preserves the existing installer channels, user-data locations, UI, browser
extension and Android app. No Android files were changed.

### Download engine and reliability

- **Standards-aware entity validation:** strong ETags prove representation
  identity; weak ETags, Last-Modified fallback and missing validators are
  handled conservatively; final redirect origins are tracked across active
  responses and persisted resume state. Conflicting entities never silently
  splice ranges.
- **Safer resume and state:** strict typed `.dlstate` validation (bounds,
  contiguous tiling, unique indices, layout consistency), stale partial/state
  cleanup, single-stream `.tmp` provenance via a persisted single layout
  sidecar, and sampled overlap verification before any existing bytes are
  reused.
- **Range and completion checks:** strict `Content-Range` start/end/total and
  `Content-Length`/identity-encoding validation, HTTP 416 and short/incorrect
  range fallback, truncated-body detection, and bounded post-transfer layout
  checks across up to eight distributed seam/midpoint windows (small plans also
  include part midpoints).
- **Trusted-checksum behavior:** MD5, SHA-256 and SHA-512 expected hashes are
  supported. A caller-supplied trusted checksum allows safe ranged transfer on
  CDNs with inconsistent per-range metadata while the final hash remains
  authoritative; checksum/layout conflicts fall back to a fresh single stream.
  Without a trusted checksum, inconsistent metadata remains a conservative
  single-stream fallback.
- **Reliability fixes:** cooperative cancellation during merge/finalization,
  deterministic cleanup of corrupt or mismatched partial data, stale direct
  files truncated before fresh plans, accurate retry classification, and
  stale-state handling on cancellation/shutdown.
- **Performance recovery without weakening integrity:** all transfer attempts,
  retries and verification probes share one warm connection pool; exact
  validated probe responses are returned to the pool; watchdog slow-shed
  compares against currently receiving peers (preventing link-wide dip abort
  waves) with cached per-tick snapshots; unusable range plans abort in-flight
  ranged bodies immediately before the existing fresh single-stream fallback;
  and the Torch CDN metadata anomaly keeps conservative single-stream fallback
  by default while caller-supplied trusted checksums allow verified ranged
  transfer. The eight verification probes and all entity/checksum checks remain.
- **Validation evidence (not a universal speed claim):** final alternating
  real-WAN on the pinned NVIDIA 581 MB source measured N13 median 371.562 s vs
  MDM 374.827 s (unpaired median -0.87%; paired median +1.33% slower), SciPy
  36.7 MB 25.203 s vs 24.510 s (+2.83%), and Torch with a caller-supplied trusted
  SHA-256 331.469 s vs MDM 354.192 s (ranged `structural+checksum`, exact;
  default no-checksum remains conservative single-stream). All completed
  external outputs matched exact size and official SHA-256; fresh-process
  cancellation/resume passed. Remaining limits include Python/OpenSSL CPU/RSS
  above native MDM and small paired WAN samples.

### Validation

- Full Python test suite: **1,713 passed, 1 skipped, 17 warnings, 80 subtests passed** (415.80 s, exit 0).
- JavaScript frontend/extension suite: **396 passed, 0 failed, 0 skipped**.
- Local adverse matrix: 24/24 exact SHA-256+SHA-512 runs across high latency,
  slow connections/ranges, resets, 429, connection limits and transient 500s.
- Installer acceptance: EXE clean install, GUI launch, installed CLI download with matching SHA-256, uninstall and upgrade from v1.5.7 passed. MSI clean install, repair, GUI launch, installed CLI download with matching SHA-256, mutual-exclusion checks, uninstall and major upgrade from a local unpublished 1.5.7.0 fixture passed. Both preserved sentinel user data. Testing used an isolated temporary Windows test account; the real user profile was untouched.
- Both installers are unsigned; Windows SmartScreen may show a warning. The
  EXE remains the default per-user/all-users installer; the MSI is per-user x64
  only. Both preserve `%LOCALAPPDATA%\N13` user data and are mutually exclusive
  installation channels.

### Install

- **EXE - `N13-Download-Manager-Setup.exe`, 26,290,601 bytes**
  - SHA-256: `dd659c366cd9cac5ee4e1a21c2542319db9c3d1747d6f3873756c3b349fbb8e9`
- **MSI - `N13-Download-Manager-Setup.msi`, 27,050,760 bytes**
  - SHA-256: `50b365b89345b7b9fe65ed0f9d765c460c82ef317c00e8e5e68aa78d1417bb38`
- Per-file checksum files and `SHA256SUMS.txt` are attached to the release.
- Previous release: [v1.5.7](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.7).

## v1.5.7 — Browser extension installation hotfix

**Browser extension installation is fixed. This hotfix restores the installed
Windows app’s one-click Chrome workflow and its connection to the extension.**

### Root causes and fixes

- **Broken extension payload in v1.5.6:** the new PyInstaller data filter passed
  each full filename as the destination folder. The installed template
  contained directories named `manifest.json/`, `background.js/`, etc., so
  installation stopped at Stage 1 with “manifest.json missing”. Files now map
  to destination directories again; machine-local `token.json` remains
  excluded.
- **Frozen native-host registration:** the guard required a loose
  `browser/native_host.py`, which no installed PyInstaller build ships. The
  frozen path now checks the real `N13.exe` and registers its per-user host
  launcher (`N13.exe --native-host`). Chrome and Edge HKCU keys are written.
- **Packaged launch action:** the native host built a source-only
  `python d.py --gui` command. It now launches the installed `N13.exe --gui`
  directly, with no Python or repository dependency.
- **Chrome 159 extension origin:** Windows derives the unpacked ID from
  SHA-256 of the uppercased path plus trailing backslash in UTF-16LE. The host
  manifest now includes that ID; installation also re-registers the host after
  Chrome records the loaded extension.
- **Truthful completion and focus handoff:** a disabled extension or failed
  native-host registration is reported as failure. `focus_window` now reaches
  its documented fallbacks when Windows raises a foreground-lock error.
- **Stale “Waiting for extension” status:** an autostart delivery now emits
  `extension_activity`, so the pill changes to “Extension connected” after an
  authenticated link is received.
- **Packaging gate:** every build validates the complete installed extension
  tree with the production manifest/file validator, not just path existence.

### Validation

- Reproduced the real installed v1.5.6 failure, then uninstalled it and tested
  the newly built v1.5.7 EXE installed over it and re-tested with an isolated
  `%LOCALAPPDATA%` and Chrome 159.0.8154.59. **Edge was not installed on the
  test machine**, so Edge was verified only through its native-host registry
  entry and allowed origins, not with a live Edge run.
- Through the actual installed N13 Browser UI, Chrome loaded the extension from
  the installed `_internal\chrome_extension`, enabled it, and reported
  “Extension installed successfully”. Reinstall produced the same success.
  Native-messaging `ping` returned `{ok:true,pong:true}`; `launch` returned
  `{ok:true,launched:true}` and started the installed `N13.exe --gui` with no
  repository or separate Python. A real browser link was accepted and
  downloaded with matching 2,004,800-byte size and SHA-256; the UI changed to
  “Extension connected”.
- EXE upgrade, clean reinstall and uninstall, plus final MSI install/uninstall,
  all succeeded. All 82 real user-data files and the unrelated preservation
  marker stayed unchanged. Android was not modified.
- **Tests:** Python **1,658 passed, 1 skipped, 68 subtests passed** (15
  warnings); JavaScript **396 passed, 0 failed**. Regression tests cover
  packaging, native host, launcher, Chrome ID, truthful installer results and
  extension status events. Real config/history hashes stayed unchanged during
  the full suite.

### Install

- **EXE — `N13-Download-Manager-Setup.exe`, 26,248,075 bytes**
  - SHA-256: `1ed57936d4501309b319e8a22f005e2532bc6639ef58e5001a6174f575f376f9`
- **MSI — `N13-Download-Manager-Setup.msi`, 27,009,800 bytes**
  - SHA-256: `a08e7bd051feffd2117401776d8466b54c1c4d40755953435bbbb67206b9a7d6`
- Per-file checksum files and `SHA256SUMS.txt` are attached to the release.

## v1.5.6 — Engine reliability, refreshed Windows experience, EXE + MSI

> **Known issue:** v1.5.6 packages the browser extension template incorrectly;
> use v1.5.7 for a working extension installer.

This Windows release hardens the adaptive download engine, finishes the
theme-aware Windows visual refresh, and adds a genuine Windows Installer (MSI)
alongside the existing EXE setup.

### Download engine

- Added latency-aware bounded range planning. On adaptive high-latency,
  non-conservative transfers of at least 64 MiB, only the final coarse range
  is split into four contiguous direct-write pieces. The change adds at most
  three requests and no extra worker, and does not alter base range sizing.
- Enforced the effective fair-share ceiling during adaptive connection growth.
- Added a bounded, expiring per-origin 429 cooldown shared by all workers and
  downloads in the process. `Retry-After` supports delta-seconds and HTTP dates;
  cancel-aware waiting and staggered recovery avoid a retry stampede. No origin
  state is persisted to disk.
- Added small, expiring per-origin capability hints so later downloads can start
  conservatively after observed server rejection. Profiles never skip range
  probing, entity checks or integrity verification.
- Strengthened completion and entity validation: a fully allocated file with
  missing ranges is not accepted; changing remote size/validators never splice
  two versions; direct-write resume keeps verified completed ranges.
- Fixed the single-stream remote-size-change retry path so it clears retained
  length state and really restarts with the new entity.
- Fixed **Open folder** for downloaded files and added focused path tests.

### Windows experience

- Refreshed the Windows product/extension icons and added theme-aware window
  and tray icons for all eight themes.
- Updated the Windows interface visuals, category navigation and speed display
  without changing Android, extension permissions or extension messaging.
- Packaging no longer bundles local machine extension configuration
  (`token.json`); the build fails if such a file enters the payload.

### Installers

- **EXE:** the existing per-user Inno Setup installer with optional all-users
  mode and in-place EXE upgrades.
- **MSI:** a new genuine per-user x64 Windows Installer package built with the
  official WiX Toolset 6.0.2 from the same validated PyInstaller bundle. It
  includes Start Menu and `dldm://` registration, native-host registration,
  normal MSI repair/upgrade/uninstall, and a major-upgrade family for future
  MSI releases.
- Both formats carry version **1.5.6.0**, publisher **N13**, the same product
  name and icon, and preserve `%LOCALAPPDATA%\N13` user data. They are mutually
  exclusive installation channels; uninstall one before installing the other.
  The MSI is per-user only and does not add an optional desktop shortcut.
- Both artifacts are unsigned; SmartScreen may warn until a code-signing
  certificate is configured.

### Validation

- Controlled engine comparisons used the real `DownloadController` and HTTP
  transport. Tail-only scheduling reduced the median completion time by 61.23%
  on the 64 MiB slow-tail scenario and 10.28% on the 128 MiB high-latency capped
  scenario; the 32 MiB scenario was parity. All 30 accepted-pair downloads and
  all 90 adverse-network runs matched the expected SHA-512.
- On the real 1.24 GB video source, **one valid alternating pair** measured
  858.906 s for isolated HEAD versus 778.453 s for the optimized tree: 9.367%
  lower completion time and 10.335% higher average throughput, with identical
  SHA-256. A second optimized trial stalled on two server ranges and was
  correctly rejected; it is excluded. The single valid pair is a directional
  observation, **not** a universal or statistically established WAN speed
  claim. The failed partial state resumed in a fresh N13 process using only
  the missing ranges and matched the reference SHA-256 and Matroska structure.
- Final validation: **1,645 passed, 1 skipped, 15 warnings, 68 subtests passed**
  in the full Python suite; a focused reliability/packaging/UI batch passed
  **509 tests with 22 subtests**; the initial browser-UI text-decoding issue
  was fixed and its affected modules then passed. The final isolated full run
  also verified that the real config, database and WAL hashes were unchanged.
  Test fixtures now isolate `%LOCALAPPDATA%` so smart-category and other
  integration tests cannot write the developer's live profile. Installer acceptance used
  the actual final artifacts: EXE upgrade from v1.5.5, clean EXE install and
  uninstall, MSI clean install/repair/major-upgrade/uninstall, native window
  startup and in-app close, mutual-exclusion checks in both directions, and
  unchanged pre-existing user-data hashes across the installer sequence.

### Install

- **EXE — `N13-Download-Manager-Setup.exe`, 26,245,664 bytes**
  - SHA-256: `18b6c0e268bbfbdce0ac47b612e374649cf7b3532ed0b33ed340a9bcc553ebb7`
- **MSI — `N13-Download-Manager-Setup.msi`, 27,009,988 bytes**
  - SHA-256: `65ec82116e4b0c19bdf49bf5753f068ad4ea63defd237e9af700c838eb4fe6bd`
- Silent MSI: `msiexec.exe /i N13-Download-Manager-Setup.msi /qn /norestart`
- Per-file checksum files and `SHA256SUMS.txt` are attached to the release.
- Supported OS: Windows 10 1809+ or Windows 11, x64. WebView2 is required for
  the GUI.
- Previous release: [v1.5.5](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.5).

## v1.5.5 — faster Chrome extension installation

This release focuses on the automatic Google Chrome extension installation
workflow. The installation sequence and fallbacks are unchanged; the work
removes expensive Windows UI Automation scans and redundant waiting.

### Installer performance

- Replaced the full-desktop UI Automation folder-picker search with a fast
  Win32 top-level window scan using the dialog class and title. UI Automation
  is now used only on the matched dialog or as a compatibility fallback.
- Added deadline-aware UI Automation traversal, so a large accessibility tree
  cannot silently overrun the requested timeout by several seconds.
- Implemented the existing depth limit and replaced list-based breadth-first
  traversal with `collections.deque`.
- Reused the Chrome window, Extensions page root, Load unpacked control and
  detected folder-picker reference between stages.
- Added a read-only Developer mode preference fast path while still verifying
  that Chrome exposes “Load unpacked”.
- Removed redundant page-readiness scans and fixed delays around navigation
  and picker closure.
- Reduced folder navigation confirmation from 15 seconds to 3 seconds; the
  existing manifest check remains the fallback when navigation cannot be
  observed.
- When Chrome is not running, it is launched directly on
  `chrome://extensions/`; the existing keyboard-navigation path remains the
  fallback when Chrome is already running or ignores the URL.
- All existing UI Automation, pywinauto, focused-window and manifest fallbacks
  remain in place.

### Developer-tested results

Four real installation runs on the developer's test machine completed in:

- **5.32 s**
- **4.01 s**
- **4.55 s**
- **4.47 s**

Average: approximately **4.59 s**. These are developer-tested results, not a
universal performance guarantee; actual time depends on Chrome, Windows,
accessibility-tree state and the machine.

### Compatibility

- No changes to the extension files, token authentication, CORS, live server,
  download engine, scheduler, database, user data or Android.
- The installer workflow, user-facing stages and success/failure semantics are
  preserved.
- Windows 10 1809+ or Windows 11, x64.

### Install

- Release-candidate installer: **25.1 MB**.
- SHA-256:
  `5519fb94fdd509f15478f397c6f12495a2a0ad593978dd7aafce38ad58b1b38f`
- Previous release: [v1.5.4](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.4).

## v1.5.4 — eight application themes

This release replaces the fixed dark/light appearance and accent picker with a
complete eight-theme system that controls the whole interface palette.

### Themes

- Eight curated palettes: **Obsidian, Crimson, Midnight, Evergreen, Noir and
  Titanium** (dark), plus **Arctic and Ivory** (light).
- One source of truth for every colour token: application, sidebar and content
  surfaces, cards and elevated panels, text and muted text, borders, buttons,
  inputs, progress, scrollbars, tooltips, dialogs and focus states.
- Settings now shows grouped preview cards with dark/light sections, a selected
  state and a subtle hover/selection animation.
- Selection applies immediately and is stored in the existing theme preference,
  so it is restored after restart.
- Existing installations migrate automatically: the previous `dark` value maps
  to **Crimson** and `light` maps to **Arctic**, preserving the existing
  red-accent dark look and the light palette.
- The title-bar toggle remembers the last dark and last light choice, and its
  icon follows the active mode.
- Full right-to-left layout is preserved. Theme names remain proper nouns;
  the dark/light group labels use the existing translated strings.
- Contrast checks cover normal text and filled-button labels across all eight
  palettes at WCAG AA.

### Compatibility

- No changes to the download engine, performance logic, scheduler, automatic
  shutdown, queue/state logic, database schema, user-data formats, browser
  extension or Android.
- Existing settings and user data are preserved. The only stored-value change
  is the automatic legacy theme-id migration described above.
- Windows 10 1809+ or Windows 11, x64.

### Install

- Release-candidate installer: **25.1 MB**.
- SHA-256:
  `3821d3bd7c001af6514a8197c0045fe142d179f84fbbad13475ee41d6bbccb78`
- Previous release: [v1.5.3](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.3).

## v1.5.3 — 62-language interface

This release expands the Windows desktop interface from English/Persian to
**62 selectable locales** with a searchable language picker, persistent
selection and right-to-left support.

### Localization

- **62 locales**, each carrying the full **1,125-key** vocabulary —
  **69,750 translation values** in total.
- Language picker with native names, search by native/English name or locale
  code, and a check mark for the current language.
- Selection is applied immediately and persists across restarts through the
  existing settings store; saved `en`/`fa` preferences migrate to `en-US`/`fa-IR`.
- English remains the fallback for any missing key. Unknown locale codes fall
  back to English.
- Full RTL layout for Persian (`fa-IR`), Arabic (`ar`), Urdu (`ur-PK`),
  Hebrew (`he-IL`) and the two Kurdish variants (`ckb-IR`, `ckb-IQ`); LTR
  locales are unaffected.
- Regional catalogs are distinct: `pt-PT`/`pt-BR`, `zh-CN`/`zh-TW`,
  `id-ID`/`ms-MY`, and Kurdish (Iran)/(Iraq) use regional terminology.
- Validation covers locale completeness, duplicate/empty keys, placeholder
  parity, Unicode NFC integrity, control characters, allowlisted English
  terms, RTL script selection and Kurdish distinctness.

**Translation quality:** the catalogs were produced with machine assistance and
have **not been reviewed by native speakers**. They should be treated as a
starting point for native review, not as professionally localized text.
Formal/informal address and regional terminology may need adjustment.

### Frontend regression fixes

- Restored `hasSchedule` and `_waitingBytes`, which are covered by the
  frontend test suite.
- Removed an unnecessary `I18N` dependency from the theme/accent preference
  module; language mirroring still defaults to `en-US`.
- Removed a dead duplicate `display` declaration on the legacy download
  header.
- Updated frontend test harnesses for the moved queue module, the new selection
  module and the region-coded locale dictionaries.

### Localization authoring tool

- Fixed Windows-path/backslash corruption in `tools/i18n_author.py`:
  worksheet values are now escaped as plain text (`\` before `"`), while
  existing catalog values are preserved as raw JavaScript source so a no-op
  re-apply cannot double-escape them.
- Added a regression test covering Windows paths, backslashes, quotes, Unicode
  and placeholders.

### Compatibility

- No changes to the download engine, scheduler, automatic shutdown, networking,
  backend APIs, user-data formats or Android.
- The only interface change is the language selector in Settings and the
  translated text.

### Install

- Windows 10 1809+ or Windows 11, x64.
- Release-candidate installer: **25.1 MB**.
- SHA-256:
  `caeb439d990a3de9592f7f4b118112cf0a1ac50b287a1c3f5042291f551bd079`
- Previous release: [v1.5.2](https://github.com/SOHAYB-N13/n13-download/releases/tag/v1.5.2).
