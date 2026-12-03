"""Reviewed allowlist of values that are correctly identical to English.

A locale may keep the English spelling of a word when that word is genuinely the
target language's own spelling (Dutch *Downloads*, Swedish *Status*, Polish
*transfer*), or when the software convention keeps an English technical noun
(Filipino *file*, *browser*).  Nothing else belongs here: the contract test fails
on every other value that still equals the English source, so this file is the
only place a gap could hide.  Every entry was reviewed by hand, key by key.

Shared by ``tools/i18n_author.py`` (authoring check) and
``tests/test_i18n_locales.py`` (contract test) so the two can never drift.
"""

SAME_OK: dict[str, set[str]] = {
    # ── Batch 1 ────────────────────────────────────────────────────────────
    "de-DE": {
        "nav.downloads", "nav.browser", "page.downloads", "page.browser",
        "sort.name_az", "sort.name_za", "batch.scan.filter", "settings.updates",
        "ov.downloads", "col.name", "col.status", "analytics.downloads",
        "category.Videos", "set.shutdown_countdown_seconds", "queue.details",
        "queue.kv_status", "props.count", "props.name", "props.status",
        "settings.group.downloads", "dlg.pri_normal", "groups.field.name",
    },
    "es-ES": {
        "status.total", "dlg.no", "settings.general", "analytics.manual",
        "category.General", "setopt.manual", "auto_shutdown.state.Error",
        "queue.kv_error", "props.no", "settings.group.general", "dlg.pri_normal",
    },
    "fr-FR": {
        "status.total", "batch.scan.destination", "col.date", "analytics.types",
        "rules.conditions", "rules.actions", "rules.condition_fields.extension",
        "category.Documents", "category.Images", "category.Archives",
        "set.accent.swatch", "queue.recommend", "settings.notifications",
        "settings.group.notifications", "groups.field.description",
    },
    "it-IT": {
        "nav.browser", "page.browser", "dlg.no", "dlg.checksum", "col.file",
        "set.user_agent", "queue.kv_checksum", "col.connections", "props.file",
        "props.checksum", "props.no", "language.group.africa",
    },
    "pt-PT": {
        "status.total", "analytics.manual", "set.user_agent", "setopt.manual",
        "dlg.pri_normal",
    },
    "pt-BR": {
        "nav.logs", "status.total", "analytics.manual", "set.user_agent",
        "setopt.manual", "dlg.pri_normal",
    },
    "ru-RU": {"set.user_agent"},
    "fa-IR": {"dlg.checksum"},

    # ── Batch 2 ────────────────────────────────────────────────────────────
    "nl-NL": {
        "nav.dashboard", "nav.downloads", "nav.browser", "page.downloads",
        "page.browser", "status.downloads", "batch.scan.filter", "settings.updates",
        "update.later", "ov.downloads", "col.status", "analytics.downloads",
        "set.accent.swatch", "queue.details", "queue.kv_status", "props.count",
        "props.status", "settings.group.downloads", "dev.platform",
        "groups.counts.total",
    },
    "tr-TR": {"status.disk", "dev.platform", "dlg.pri_normal"},

    # ── Batch 3 ────────────────────────────────────────────────────────────
    "id-ID": {
        "status.total", "status.disk", "dlg.checksum", "col.status", "analytics.data",
        "analytics.manual", "rules.condition_fields.domain", "setopt.manual",
        "queue.kv_status", "queue.kv_checksum", "props.checksum", "props.transfer",
        "props.status", "dev.platform", "dlg.pri_normal",
    },
    "ms-MY": {
        "col.status", "analytics.data", "analytics.manual",
        "rules.condition_fields.domain", "setopt.manual", "queue.kv_status",
        "props.status", "dev.platform",
    },
    "fil-PH": {
        # Filipino UI convention keeps these English technical nouns as-is.
        "page.dashboard", "page.browser", "status.disk", "dlg.clipboard",
        "dlg.checksum", "batch.scan.filter", "browser.address",
        "settings.bandwidth", "settings.network", "col.file", "analytics.data",
        "rules.default", "rules.condition_fields.extension",
        "rules.condition_fields.domain", "set.user_agent", "set.accent.swatch",
        "set.devtools", "queue.bandwidth", "auto_shutdown.state.Error",
        "queue.tab_timeline", "queue.tab_advanced", "queue.kv_error",
        "queue.kv_checksum", "props.file", "props.url", "props.checksum",
        "settings.developer", "settings.group.advanced", "settings.group.developer",
        "dev.platform", "dlg.pri_normal", "groups.default_name",
        "nav.dashboard", "nav.browser", "queue.shutdown_card",
        "language.group.kurdish",
    },
    "cs-CZ": {"status.disk", "analytics.data"},
    "sk-SK": {"status.disk", "batch.scan.filter"},
    "hu-HU": {"dev.platform"},
    "ro-RO": {
        "page.browser", "status.total", "dlg.clipboard", "batch.scan.result_duplicates",
        "settings.general", "analytics.manual", "category.General", "set.accent.swatch",
        "setopt.manual", "tray.active", "props.transfer", "settings.group.general",
        "groups.counts.active", "nav.browser", "filter.active",
        "language.group.africa",
    },
    "hr-HR": {"status.disk"},
    "sv-SE": {
        "status.disk", "batch.scan.filter", "col.status", "analytics.data",
        "set.accent.swatch", "queue.kv_status", "props.status", "dlg.pri_normal",
    },

    # ── Earlier core catalogs ──────────────────────────────────────────────
    "az-AZ": {"status.disk", "dlg.pri_normal"},
    "nb-NO": {
        "status.disk", "batch.scan.filter", "col.status", "analytics.data",
        "rules.test", "set.user_agent", "queue.kv_status", "props.status",
        "dlg.pri_normal", "groups.pause", "act.pause",
    },
    "uz-UZ": {"status.disk"},
    "lv-LV": {"col.progress"},
    "et-EE": {"batch.scan.filter"},
    "sw-KE": {"dlg.checksum", "analytics.data", "queue.kv_checksum", "props.checksum"},
    "ha-NG": {
        "nav.dashboard", "dlg.checksum", "queue.kv_checksum", "props.checksum",
    },
    "af-ZA": {
        "nav.logs", "batch.scan.filter", "update.later", "col.status",
        "analytics.data", "queue.kv_status", "props.status", "dev.platform",
    },
    "da-DK": {
        "page.downloads", "page.browser", "status.downloads", "status.disk",
        "dlg.download_btn", "batch.scan.filter", "batch.scan.destination",
        "batch.scan.status.timeout", "ov.downloads", "col.status",
        "analytics.downloads", "analytics.data", "rules.test",
        "set.accent.swatch", "queue.kv_status", "clip.download_now",
        "props.count", "props.status", "settings.group.downloads", "dev.platform",
        "nav.downloads", "nav.browser", "act.pause", "dlg.pri_normal",
        "groups.pause", "groups.counts.total",
    },
    "bs-BA": {"status.disk", "batch.scan.filter"},
    "sq-AL": {"setopt.manual", "dlg.pri_normal"},
}
