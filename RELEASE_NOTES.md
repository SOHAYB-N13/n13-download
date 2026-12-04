# N13 Download Manager — Release notes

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
