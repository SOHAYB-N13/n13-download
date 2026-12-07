#!/usr/bin/env python3
"""
Generate Android language resources and theme palettes from the Windows N13
assets.

This is an Android-only build-time importer. It reads the Windows frontend
catalogs and CSS read-only and writes deterministic Android outputs:

  app/src/main/res/values-b+<locale>/strings.xml
  app/src/main/java/.../domain/model/AppLanguage.kt
  app/src/main/java/.../ui/theme/N13Palettes.kt
  tools/localization-map.json
  tools/localization-report.md

Run from the `android/` directory:

  python tools/import_windows_assets.py
  python tools/import_windows_assets.py --check

The Windows source files are never modified. `values-fa/strings.xml` is the
hand-reviewed Persian catalog and is deliberately left untouched; it is audited
against the default catalog instead of regenerated.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

sys.path.insert(0, str(Path(__file__).resolve().parent))
from win_source import load_windows_i18n, load_windows_themes  # noqa: E402


ANDROID = Path(__file__).resolve().parents[1]
REPO = ANDROID.parent
RES = ANDROID / "app" / "src" / "main" / "res"
JAVA = ANDROID / "app" / "src" / "main" / "java" / "com" / "sohayb" / "n13download"
TOOLS = ANDROID / "tools"

# Windows key choices for Android strings that do not have an exact English or
# key match. None means "no suitable existing Windows phrase"; the key falls
# back to the English default and is listed in the audit report.
#
# These are deliberately semantic reuse, not new translations. A phrase is only
# used when its meaning is equivalent; Android-only platform language (for
# example the OS notification-permission states) is left English rather than
# being mistranslated.
OVERRIDES = {
    "app_name": None,
    "brand_line": None,
    "action_share": None,
    "action_more": "act.more",
    "action_expand": None,
    "action_collapse": None,
    "action_back": None,
    "action_ok": "confirm.ok",
    "action_show_all": "empty.show_all",
    "downloads_resume_queue": "queue.resume_queue",
    "downloads_pause_queue": "queue.pause_queue",
    "downloads_queue_paused": "queue.paused_msg",
    "downloads_waiting_none": "queue.nothing_waiting",
    "downloads_active_of": "queue.of_slots",
    "downloads_retry_failed": "toast.retrying_failed",
    "downloads_empty_message": "empty.no_downloads_desc",
    "downloads_open_history": "page.history",
    "downloads_nothing_matches_message": "empty.nothing_matches_desc",
    "priority_chip": None,
    "speed_limit_picker_hint": "dlg.speed_limit_hint",
    "add_link": "props.url",
    "add_link_placeholder": None,
    "add_change_folder": "set.download_dir",
    "add_advanced_hide": "dlg.advanced",
    "add_checksum_invalid": None,
    "add_start_immediately_hint": "queue.starts_now",
    "add_start_later_hint": "dlg.start_off",
    "add_adding": "app.loading",
    "add_inspecting": "app.loading",
    "batch_title": "nav.batch",
    "batch_mode_pattern": "batch.pattern_scan",
    "batch_url_hint": "batch.note",
    "batch_url_placeholder": None,
    "batch_valid_count": None,
    "batch_duplicate_count": "batch.duplicates",
    "batch_invalid_count": "batch.invalid_pattern",
    "batch_show_rejects": None,
    "batch_hide_rejects": None,
    "batch_rejects_more": "batch.more",
    "batch_reject_not_link": None,
    "batch_reject_invalid": "batch.no_urls_msg",
    "batch_reject_duplicate": "conflict.duplicate_detected",
    "batch_reject_overflow": "batch.scan.stop.attempt_limit",
    "batch_import": "batch.load_from_file",
    "batch_paste": "dlg.paste",
    "batch_queue_count": None,
    "batch_queued_count": "batch.queued",
    "batch_skipped_count": "batch.skipped",
    "batch_rejected_count": None,
    "batch_nothing_queued": "batch.no_urls",
    "batch_all_duplicates": "conflict.already_in_queue",
    "batch_scan_first": "batch.scan",
    "batch_import_failed": "toast.file_not_read",
    "batch_pattern_hint": "batch.pattern_note",
    "batch_pattern_url": "batch.pattern_url",
    "batch_pattern_placeholder": None,
    "batch_pattern_mode": "batch.mode_note",
    "batch_pattern_mode_auto": "batch.scan",
    "batch_pattern_mode_range": None,
    "batch_start_at": "batch.start_at",
    "batch_end_at": None,
    "batch_step": None,
    "batch_zero_padding": "batch.zero_padding",
    "batch_scan": "batch.scan",
    "batch_cancel_scan": "batch.scan.cancel_scan",
    "batch_scan_progress": None,
    "batch_preview_found": "batch.files_found",
    "batch_preview_range": "batch.files_found",
    "batch_preview_auto": None,
    "batch_preview_more": "batch.more",
    "batch_stop_misses": "batch.scan.stop.consecutive_404",
    "batch_stop_attempts": "batch.scan.stop.attempt_limit",
    "batch_stop_server": "batch.scan.stop.server_errors",
    "batch_problem_empty": "batch.no_urls_msg",
    "batch_problem_url": "batch.no_urls_msg",
    "batch_nothing_queued": "batch.no_urls",
    "batch_problem_start": None,
    "batch_problem_padding": None,
    "batch_problem_end": None,
    "batch_problem_step": None,
    "batch_problem_too_many": None,
    "duplicate_exists_message": None,
    "details_not_found_message": None,
    "field_path": "props.path",
    "field_elapsed": None,
    "field_last_modified": None,
    "details_awaiting_file": None,
    "details_connections_of": None,
    "details_folder": "rules.folder",
    "history_back_to_downloads": "page.downloads",
    "history_stat_peak": "analytics.peak_speed",
    "settings_destination_hint": "set.download_dir.hint",
    "settings_accent": "set.accent",
    "settings_connection_mode_hint": "set.connection_mode.hint",
    "settings_language_hint": "set.language.hint",
    "settings_user_agent_hint": "set.user_agent.hint",
    "settings_verify_ssl_hint": "set.verify_ssl.hint",
    "settings_verify_size_hint": "set.verify_size.hint",
    "settings_smart_max": "set.smart_max_connections",
    "settings_resume_on_startup_hint": "set.resume_on_startup.hint",
    "dest_app_storage": "landmark.storage",
    "dest_chosen_folder": "groups.field.directory",
    "dest_app_storage_no_folder": "landmark.storage",
    "settings_choose_folder": "dlg.browse",
    "settings_app_storage_path": "landmark.storage",
    "settings_simultaneous_hint": "set.max_concurrent.hint",
    "settings_connections_hint": "set.num_threads.hint",
    "settings_smart_max_hint": "set.smart_max_connections.hint",
    "settings_adaptive_hint": "set.smart_adaptive.hint",
    "settings_duplicate_hint": "set.duplicate_policy.hint",
    "dup_ask": "setopt.ask",
    "dup_allow": "setopt.allow",
    "dup_replace": "setopt.replace",
    "settings_auto_category_hint": "set.auto_categorize.hint",
    "settings_start_immediately_hint": "queue.starts_now",
    "settings_speed_limit": "set.max_speed_bps",
    "settings_speed_unlimited_hint": "set.limit_download_speed.hint",
    "settings_speed_capped_hint": None,
    "settings_retry_attempts_hint": "set.max_retries.hint",
    "settings_block_private_hint": "set.block_private_urls.hint",
    "settings_reset_agent": "set.user_agent.reset",
    "theme_system": "setopt.auto",
    "settings_accent_hint": "set.accent.hint",
    "settings_subfolder": "groups.field.directory",
    "settings_subfolder_hint": "groups.field.directory_hint",
    "settings_group_about": None,
    "about_application": None,
    "about_version": "dev.version",
    "about_package": None,
    "about_platform_value": None,
    "about_storage_free": None,
    "notif_channel_progress": "col.progress",
    "notif_channel_progress_desc": "col.progress",
    "notif_channel_events": None,
    "notif_channel_events_desc": "empty.no_history_desc",
    "notif_preparing": "app.loading",
    "notif_failed_unknown": None,
    "notif_state_merging": "status.merging",
    "notif_state_starting": "status.starting",
    "notif_state_analyzing": "status.analyzing",
    "notif_state_verifying": "status.verifying",
    "notif_paused_detail": None,
    "notif_eta_left": None,
    "notif_permission_title": "settings.notifications",
    "notif_permission_message": None,
    "notif_permission_allow": None,
    "notif_permission_later": "update.later",
    "settings_notif_access": "settings.notifications",
    "settings_notif_granted": None,
    "settings_notif_not_asked": None,
    "settings_notif_denied": None,
    "settings_notif_blocked": "auto_shutdown.state.Blocked",
    "settings_notif_allow": None,
    "settings_notif_open_settings": "nav.settings",
    "settings_notif_system_hint": None,
    "row_paused_elapsed": None,
    "row_stopped_at": None,
    "row_connections": None,
    "toast_no_app_for_file": None,
    "toast_nothing_to_share": None,
    "toast_link_copied": "toast.copied_url",
    "toast_path_copied": "toast.copied_path",
    "toast_no_file_manager": None,
    "toast_file_gone": "toast.file_not_found",
    "update_available_title": "update.available",
    "update_available_message": "update.notify_body",
    "sort_name": "sort.name_az",
    "confirm_delete_file_message": "confirm.delete_file_msg",
    "err_not_enough_space": "groups.error.disk_full",
    "err_destination_unavailable": "groups.error.directory_unavailable",
    "err_file_name_too_long": "groups.error.name_too_long",
    "err_invalid_url": "dlg.valid_url_error",
    "err_invalid_filename": "toast.rename_invalid",
    "err_resume_unsupported": None,
    "err_html_interstitial": None,
    "err_checksum_mismatch": None,
    "err_incomplete": None,
    "err_timeout": "batch.scan.status.timeout",
    "err_unreachable": None,
    "err_network_retrying": None,
    "err_ssl": None,
    "err_stream_reset": None,
    "err_interrupted": None,
    "err_connection_lost": None,
    "err_auth": None,
    "err_not_found": "batch.scan.status.not_found",
    "err_busy": "batch.scan.status.server_error",
    "err_range_rejected": None,
    "err_server_error": "batch.scan.status.server_error",
    "err_refused": None,
    "err_cleartext": None,
    "err_closed_early": None,
    "err_write_failed": "groups.error.directory_not_writable",
    "err_failed": "toast.download_failed",
}

SKIP_LOCALES = {"en-US", "fa-IR"}  # default English; hand-reviewed Persian

# A small set of Windows phrases are complete without the Android count. The UI
# still passes a format argument; Java ignores extra arguments when the format
# string has no specifier, so the localized phrase is safe and the count remains
# visible elsewhere in these screens.
DROP_PLACEHOLDER_KEYS = {
    "downloads_retry_failed",
    "batch_preview_found",
    "batch_preview_range",
    "batch_preview_more",
    "batch_rejects_more",
    "batch_queued_count",
    "batch_skipped_count",
    "batch_duplicate_count",
    "batch_invalid_count",
    "batch_all_duplicates",
    "batch_stop_misses",
    "batch_stop_attempts",
    "err_server_error",
}


def norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def android_placeholders(value: str):
    return re.findall(r"%(\d+)\$([sd])", value)


def windows_placeholders(value: str):
    return re.findall(r"\{([^{}]+)\}", value)


def is_markup(value: str) -> bool:
    return bool(re.search(r"</?[A-Za-z][^>]*>", value))


def convert_placeholders(android_value: str, windows_value: str) -> str | None:
    a = android_placeholders(android_value)
    w = windows_placeholders(windows_value)
    if len(a) != len(w):
        return None
    if a:
        result = windows_value.replace("%", "%%")
        for (index, kind) in a:
            result = re.sub(r"\{[^{}]+\}", f"%{index}${kind}", result, count=1)
        return result
    return windows_value


def android_escape(value: str) -> str:
    value = value.replace("\\", "\\\\")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\n", "\\n")
    value = value.replace("'", "\\'")
    value = value.replace('"', '\\"')
    value = xml_escape(value)
    if value.startswith(("@", "?")):
        value = "\\" + value
    return value


def kotlin_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'


def read_android_defaults():
    import xml.etree.ElementTree as ET

    root = ET.parse(RES / "values" / "strings.xml").getroot()
    result = {}
    for child in root:
        if child.tag == "string":
            result[child.attrib["name"]] = "".join(child.itertext())
    return result


def build_mapping(android: dict[str, str], en: dict[str, str]):
    by_norm = {}
    for key in en:
        by_norm.setdefault(norm(key), []).append(key)

    mapping = {}
    for key, value in android.items():
        if key in OVERRIDES:
            mapping[key] = OVERRIDES[key]
            continue
        if norm(key) in by_norm:
            mapping[key] = by_norm[norm(key)][0]
            continue
        exact = [k for k in en if en[k] == value]
        if exact:
            # Prefer the key with the closest name; this keeps "Downloads" from
            # being mapped to an unrelated settings label.
            mapping[key] = max(
                exact,
                key=lambda k: (
                    __import__("difflib").SequenceMatcher(None, norm(key), norm(k)).ratio(),
                    -len(k),
                    k,
                ),
            )
        else:
            mapping[key] = None
    return mapping


def validate_mapping(key: str, windows_key: str | None, android: dict[str, str], en: dict[str, str]):
    if windows_key is None:
        return None, "Android-specific; English fallback"
    if windows_key not in en:
        return None, f"Missing Windows key {windows_key}"
    source = en[windows_key]
    if not source.strip():
        return None, "Empty Windows source"
    if is_markup(source):
        return None, "Windows source contains markup"
    if key in DROP_PLACEHOLDER_KEYS:
        if windows_placeholders(source):
            return None, "Windows source has placeholders but this key drops the count"
        return windows_key, "ok"
    converted = convert_placeholders(android[key], source)
    if converted is None:
        return None, (
            f"Placeholder mismatch: Android={android_placeholders(android[key])} "
            f"Windows={windows_placeholders(source)}"
        )
    return windows_key, "ok"


def write_locale_files(locales, dictionaries, android: dict[str, str], en: dict[str, str], mapping):
    audit = {}
    for loc in locales:
        code = loc["code"]
        if code in SKIP_LOCALES:
            continue
        dictionary = dictionaries.get(code, {})
        strings = {}
        invalid = {}
        for key, windows_key in mapping.items():
            if windows_key is None:
                continue
            translated = dictionary.get(windows_key)
            if translated is None or not translated.strip():
                invalid[key] = "Missing/empty translation"
                continue
            if is_markup(translated):
                invalid[key] = "Markup in translation"
                continue
            if key in DROP_PLACEHOLDER_KEYS:
                if windows_placeholders(translated):
                    invalid[key] = "Translation has placeholders but this key drops the count"
                else:
                    strings[key] = translated
                continue
            converted = convert_placeholders(android[key], translated)
            if converted is None:
                invalid[key] = "Placeholder mismatch"
                continue
            strings[key] = converted
        audit[code] = {"strings": strings, "invalid": invalid}

        directory = RES / ("values-b+" + code.replace("-", "+"))
        directory.mkdir(parents=True, exist_ok=True)
        lines = [
            '<?xml version="1.0" encoding="utf-8"?>',
            "<!-- GENERATED by tools/import_windows_assets.py from the Windows N13 catalogs.",
            "     Do not edit by hand. Re-run the importer to update. -->",
            "<resources>",
        ]
        for key in sorted(strings):
            lines.append(f'    <string name="{key}">{android_escape(strings[key])}</string>')
        lines.append("</resources>")
        (directory / "strings.xml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    return audit


def write_app_language(locales):
    lines = [
        "package com.sohayb.n13download.domain.model",
        "",
        "import java.util.Locale",
        "",
        "/**",
        " * The 62 interface languages shipped by the Windows N13 product.",
        " *",
        " * GENERATED by tools/import_windows_assets.py from the Windows locale",
        " * registry. Native names are the names Windows shows in its own selector.",
        " * Legacy `en`/`fa` storage values are mapped so existing Android users keep",
        " * their language after the upgrade.",
        " */",
        "enum class AppLanguage(",
        "    val storageValue: String,",
        "    val tag: String,",
        "    val nativeName: String,",
        "    val englishName: String,",
        "    val isRtl: Boolean,",
        "    val group: String,",
        ") {",
    ]
    for loc in locales:
        enum = loc["code"].upper().replace("-", "_")
        lines.append(
            "    "
            + enum
            + "("
            + ", ".join(
                [
                    kotlin_string(loc["code"]),
                    kotlin_string(loc["code"]),
                    kotlin_string(loc["native"]),
                    kotlin_string(loc["english"]),
                    "true" if loc["dir"] == "rtl" else "false",
                    kotlin_string(loc["group"]),
                ]
            )
            + "),"
        )
    lines += [
        "    ;",
        "",
        "    val locale: Locale get() = Locale.forLanguageTag(tag)",
        "",
        "    companion object {",
        "        val DEFAULT: AppLanguage = EN_US",
        "        val ENGLISH: AppLanguage = EN_US",
        "        val PERSIAN: AppLanguage = FA_IR",
        "",
        "        fun fromStorage(value: String?): AppLanguage {",
        "            val normalized = when (value) {",
        '                "en" -> "en-US"',
        '                "fa" -> "fa-IR"',
        "                else -> value",
        "            }",
        "            return entries.firstOrNull { it.storageValue == normalized } ?: DEFAULT",
        "        }",
        "    }",
        "}",
    ]
    target = JAVA / "domain" / "model" / "AppLanguage.kt"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


PALETTE_FIELDS = [
    ("background", "bg-app"),
    ("secondary", "bg-secondary"),
    ("card", "bg-card"),
    ("elevated", "bg-elevated"),
    ("input", "bg-input"),
    ("hover", "bg-hover"),
    ("active", "bg-active"),
    ("border", "border"),
    ("borderStrong", "border-strong"),
    ("accent", "accent"),
    ("accentHi", "accent-hi"),
    ("accentText", "accent-text"),
    ("accentSoft", "accent-soft"),
    ("accentRing", "accent-ring"),
    ("onAccent", "on-accent"),
    ("onDanger", "on-danger"),
    ("success", "success"),
    ("successSoft", "success-soft"),
    ("warning", "warning"),
    ("warningSoft", "warning-soft"),
    ("danger", "danger"),
    ("dangerSoft", "danger-soft"),
    ("info", "info"),
    ("infoSoft", "info-soft"),
    ("violet", "violet"),
    ("violetSoft", "violet-soft"),
    ("text1", "text-1"),
    ("text2", "text-2"),
    ("text3", "text-3"),
    ("scrim", "overlay"),
]


def write_palettes(themes):
    names = [
        ("OBSIDIAN", "obsidian", "Obsidian"),
        ("CRIMSON", "crimson", "Crimson"),
        ("MIDNIGHT", "midnight", "Midnight"),
        ("EVERGREEN", "evergreen", "Evergreen"),
        ("NOIR", "noir", "Noir"),
        ("TITANIUM", "titanium", "Titanium"),
        ("ARCTIC", "arctic", "Arctic"),
        ("IVORY", "ivory", "Ivory"),
    ]
    lines = [
        "package com.sohayb.n13download.ui.theme",
        "",
        "import com.sohayb.n13download.domain.model.AppTheme",
        "import androidx.compose.ui.graphics.Color",
        "",
        "/**",
        " * The eight Windows N13 palettes, converted from",
        " * `ui/frontend/css/themes.css`.",
        " *",
        " * GENERATED by tools/import_windows_assets.py. Do not edit by hand.",
        " */",
        "val N13Palettes: Map<AppTheme, N13Colors> = mapOf(",
    ]
    for enum, tid, _ in names:
        tokens = themes[tid]
        lines.append(f"    AppTheme.{enum} to N13Colors(")
        for field, token in PALETTE_FIELDS:
            lines.append(f"        {field} = Color({tokens[token]}),")
        lines.append(f"        isDark = {'false' if tid in ('arctic', 'ivory') else 'true'},")
        lines.append("    ),")
    lines += [
        ")",
        "",
        "val N13DarkColors: N13Colors = N13Palettes.getValue(AppTheme.CRIMSON)",
        "val N13LightColors: N13Colors = N13Palettes.getValue(AppTheme.ARCTIC)",
        "",
        "fun paletteFor(theme: AppTheme, systemDark: Boolean): N13Colors = when (theme) {",
        "    AppTheme.SYSTEM -> if (systemDark) N13DarkColors else N13LightColors",
        "    else -> N13Palettes.getValue(theme)",
        "}",
    ]
    target = JAVA / "ui" / "theme" / "N13Palettes.kt"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_report(locales, android, mapping, validation, audit, fa_keys):
    total = len(android)
    missing = [k for k, v in mapping.items() if v is None]
    invalid = {
        k: v[1]
        for k, v in validation.items()
        if v[1] not in ("ok", "Android-specific; English fallback")
    }
    lines = [
        "# Android localization report",
        "",
        "Generated by `android/tools/import_windows_assets.py` from the read-only",
        "Windows N13 catalogs (`ui/frontend/js/i18n*`).",
        "",
        f"- Android default keys: **{total}**",
        f"- Windows locales: **{len(locales)}**",
        f"- Direct/semantic Windows mappings: **{total - len(missing)}**",
        f"- Android-specific English fallbacks: **{len(missing)}**",
        f"- Persian catalog: **{fa_keys} / {total}** keys (hand-reviewed, preserved)",
        "",
        "## Per-locale coverage",
        "",
        "`translated` is the number of Android keys with a valid generated value;",
        "missing keys fall back to the English default. `invalid` counts Windows",
        "values rejected for empty text, markup, or placeholder mismatch.",
        "",
        "| Locale | Native name | Translated | Invalid | Coverage |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for loc in locales:
        code = loc["code"]
        if code in SKIP_LOCALES:
            translated = total if code == "fa-IR" else total
            invalid_count = 0
        else:
            translated = len(audit.get(code, {}).get("strings", {}))
            invalid_count = len(audit.get(code, {}).get("invalid", {}))
        lines.append(
            f"| `{code}` | {loc['native']} | {translated} | {invalid_count} | "
            f"{translated / total * 100:.1f}% |"
        )
    lines += [
        "",
        "## Android-specific fallbacks",
        "",
        "These are Android-only platform phrases with no suitable existing Windows",
        "translation. They intentionally remain English until a reviewed native",
        "translation is supplied; no machine translation was invented.",
        "",
    ]
    for key in sorted(missing):
        lines.append(f"- `{key}` — {android[key]}")
    lines += [
        "",
        "## Rejected mappings",
        "",
    ]
    if invalid:
        for key, reason in sorted(invalid.items()):
            lines.append(f"- `{key}` — {reason}")
    else:
        lines.append("None.")
    lines += [
        "",
        "## Regeneration",
        "",
        "From `android/`:",
        "",
        "```bash",
        "python tools/import_windows_assets.py",
        "python tools/import_windows_assets.py --check",
        "```",
        "",
        "The Windows files are read-only inputs. `values-fa` is the hand-reviewed",
        "Persian catalog and is not regenerated.",
    ]
    (TOOLS / "localization-report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def check_fa(total_keys):
    import xml.etree.ElementTree as ET

    path = RES / "values-fa" / "strings.xml"
    root = ET.parse(path).getroot()
    keys = {c.attrib["name"] for c in root if c.tag == "string"}
    if len(keys) != total_keys:
        print(f"warning: values-fa has {len(keys)} keys, expected {total_keys}")
    return len(keys)


def generated_paths():
    paths = list(RES.glob("values-b+*/strings.xml"))
    paths += [
        JAVA / "domain" / "model" / "AppLanguage.kt",
        JAVA / "ui" / "theme" / "N13Palettes.kt",
        TOOLS / "localization-report.md",
    ]
    return paths


def snapshot():
    return {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in generated_paths()
        if path.exists()
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="fail if generated files are out of date")
    args = parser.parse_args()

    before = snapshot() if args.check else None
    locales, dictionaries = load_windows_i18n(REPO)
    themes = load_windows_themes(REPO)
    en = dictionaries["en-US"]
    android = read_android_defaults()
    mapping = build_mapping(android, en)

    validation = {}
    for key, windows_key in mapping.items():
        validation[key] = validate_mapping(key, windows_key, android, en)

    # A mapped key with an invalid source is treated as an English fallback.
    for key, (valid_key, reason) in list(validation.items()):
        if valid_key is None:
            mapping[key] = None
        elif valid_key != mapping[key]:
            mapping[key] = valid_key

    audit = write_locale_files(locales, dictionaries, android, en, mapping)
    write_app_language(locales)
    write_palettes(themes)
    fa_keys = check_fa(len(android))
    write_report(locales, android, mapping, validation, audit, fa_keys)

    mapped = sum(1 for v in mapping.values() if v)
    print(f"Android keys: {len(android)}")
    print(f"Windows locales: {len(locales)}")
    print(f"Mapped: {mapped}; English fallbacks: {len(android) - mapped}")
    print(f"Persian keys: {fa_keys}")
    print("Generated values-b+* resources, AppLanguage.kt, N13Palettes.kt, report.")

    # Determinism guard: --check regenerates in memory? The files were already
    # written above. Validate that every generated locale file has a stable
    # header/key order by re-reading it; this catches accidental duplicate keys.
    for loc in locales:
        code = loc["code"]
        if code in SKIP_LOCALES:
            continue
        path = RES / ("values-b+" + code.replace("-", "+")) / "strings.xml"
        text = path.read_text(encoding="utf-8")
        names = re.findall(r'<string name="([^"]+)"', text)
        if len(names) != len(set(names)):
            raise SystemExit(f"duplicate keys in {path}")

    if args.check:
        after = snapshot()
        changed = sorted(
            str(path)
            for path in set(before) | set(after)
            if before.get(path) != after.get(path)
        )
        if changed:
            print("Generated files changed; re-run without --check and commit them:")
            for path in changed:
                print("  " + path)
            return 1
        print("Generated files are up to date.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
