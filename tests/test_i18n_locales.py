"""Contract tests for the 62-locale interface catalogs.

The catalogs are plain JavaScript, so these tests parse them exactly the way the
browser loads them: the registry in ``i18n.js`` plus the ``registerLocale``
calls in ``js/i18n/*.js``.  No browser or Node.js is required.

Every locale must carry the full vocabulary of the en-US source catalog.  A key
that is absent still falls back to English at runtime, which is what keeps the
application usable while a translation is in progress, but it is *not* counted
as translated content here: these tests treat a missing key, an empty value and
a value that is simply the English text as failures.

Run a single locale:

    pytest tests/test_i18n_locales.py -k de-DE

Print the coverage table:

    pytest tests/test_i18n_locales.py -k progress -s
"""

from __future__ import annotations

import re
import sys
import unicodedata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "ui" / "frontend"
I18N = FRONTEND / "js" / "i18n.js"
CATALOG_DIR = FRONTEND / "js" / "i18n"

VALUE_RE = re.compile(r'"((?:[^"\\]|\\.)*)"\s*:\s*"((?:[^"\\]|\\.)*)"')
PLACEHOLDER_RE = re.compile(r"\{([^}]+)\}")
SUFFIX_RE = re.compile(r"\{s\}")

RTL_CODES = {"fa-IR", "ar", "ur-PK", "he-IL", "ckb-IR", "ckb-IQ"}

# Proper nouns, product names, protocols and format tokens that are legitimately
# identical to English in every catalog.
TECHNICAL_TERMS = {
    "N13", "Chrome", "Edge", "Windows", "JSON", "MD5", "SHA-256", "SHA-1",
    "SSL", "MIME", "URL", "URLs", "HTTP", "HTTPS", "SSRF", "Proxy", "Token",
    "Host", "Server", "Threads", "SmartOptimizer", "dldm", "English", "فارسی",
    "Live", "ETA", "Ctrl", "KB/s", "MB/s", "User", "agent", "Agent", "ID",
    "API", "CPU", "GPU", "IP", "TCP", "UDP", "DNS", "CDN", "Cookie", "Cookies",
    "Smart", "MD4", "CRC", "SHA-512", "Email", "USB", "Linux", "macOS",
    "Android", "chrome", "extensions",
}

# Values made only of digits, units and separators never need translating.
NUMERIC_RE = re.compile(r"[\d\s.,:/·%–\-]*(?:[KMGT]B/s[\d\s.,:/·%–\-]*)*")

# Keys whose English text ends in a plural suffix placeholder.  ``{s}`` is
# replaced with "" for one item and "s" for many, so a translation may repeat it
# (Spanish "válida{s}") or drop it when the language pluralises differently
# (Italian "validi").
PLURAL_SUFFIX_KEYS = {"batch.valid_urls", "fmt.connections_live"}

# Keys where {s} is a real value (seconds), not the English plural suffix.
NON_PLURAL_SUFFIX_KEYS = {"fmt.duration_short"}

# Values that are identical to English on purpose: shared loanwords the target
# language really uses.  Each entry is reviewed by hand, not generated.
sys.path.insert(0, str(ROOT / "tools"))
from i18n_allowlist import SAME_OK as SAME_AS_ENGLISH  # noqa: E402


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #

def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _registry() -> list[dict[str, str]]:
    text = _read(I18N)
    block = text[text.index("locales: ["):]
    block = block[: block.index("],")]
    pattern = re.compile(
        r'\{\s*code:\s*"([^"]+)",\s*native:\s*"([^"]+)",\s*'
        r'english:\s*"([^"]+)",\s*dir:\s*"([^"]+)",\s*group:\s*"([^"]+)"\s*\}'
    )
    return [
        {"code": c, "native": n, "english": e, "dir": d, "group": g}
        for c, n, e, d, g in pattern.findall(block)
    ]


def _legacy_catalog(anchor: str, end: str) -> dict[str, str]:
    text = _read(I18N)
    start = text.index(anchor)
    stop = text.index(end, start)
    return {k: v for k, v in VALUE_RE.findall(text[start:stop])}


def _catalogs() -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for path in sorted(CATALOG_DIR.glob("catalogs-*.js")):
        text = _read(path)
        for match in re.finditer(
            r'I18N\.registerLocale\("([^"]+)",\s*\{(.*?)\n\}\);', text, re.S
        ):
            out[match.group(1)] = {k: v for k, v in VALUE_RE.findall(match.group(2))}
    return out


REGISTRY = _registry()
CODES = [entry["code"] for entry in REGISTRY]
CATALOGS = _catalogs()
EN = _legacy_catalog('"en-US": {', '"fa-IR": {')
FA = _legacy_catalog('"fa-IR": {', "\n  },")
ALL = {**CATALOGS, "en-US": EN, "fa-IR": FA}


def _source() -> dict[str, str]:
    return EN


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _placeholders(value: str) -> list[str]:
    return [p for p in PLACEHOLDER_RE.findall(value) if p != "s"]


def _looks_untranslated(value: str, english: str) -> bool:
    if value != english:
        return False
    if not any(ch.isalpha() for ch in PLACEHOLDER_RE.sub("", value)):
        return False  # placeholder-only value such as "{error}" or "{start} → {stop}"
    if english in TECHNICAL_TERMS:
        return False
    if NUMERIC_RE.fullmatch(english):
        return False
    return True


# --------------------------------------------------------------------------- #
# Registry and selector
# --------------------------------------------------------------------------- #

def test_registry_has_62_unique_locales() -> None:
    assert len(REGISTRY) == 62, f"registry has {len(REGISTRY)} locales"
    assert len(set(CODES)) == 62, "locale codes are not unique"
    assert len({e["native"] for e in REGISTRY}) == 62, "native names are not unique"
    assert len({e["english"] for e in REGISTRY}) == 62, "English names are not unique"


def test_registry_directions_are_valid() -> None:
    assert all(e["dir"] in {"ltr", "rtl"} for e in REGISTRY)
    assert {e["code"] for e in REGISTRY if e["dir"] == "rtl"} == RTL_CODES


def test_registry_groups_cover_every_locale() -> None:
    groups = {e["group"] for e in REGISTRY}
    assert groups == {"major", "asia", "central", "north", "africa", "kurdish"}
    assert all(e["group"] in groups for e in REGISTRY)


def test_selector_metadata_is_searchable() -> None:
    # The language dialog filters on both the native and the English name, so
    # both must be present for every entry.
    for entry in REGISTRY:
        assert entry["native"].strip(), entry["code"]
        assert entry["english"].strip(), entry["code"]


def test_legacy_language_codes_are_mapped() -> None:
    text = _read(I18N)
    # Saved v1.5.x preferences use "en"/"fa"; both must normalize to the new
    # region codes without asking the user to choose again.
    assert 'legacy = { en: "en-US", fa: "fa-IR" }' in text
    assert 'return this.locales.some((l) => l.code === next) ? next : "en-US";' in text


# --------------------------------------------------------------------------- #
# Source catalog
# --------------------------------------------------------------------------- #

def test_source_catalog_shape() -> None:
    assert len(EN) == 1125, f"en-US has {len(EN)} keys"
    assert len(FA) == 1125, f"fa-IR has {len(FA)} keys"
    assert not [k for k, v in EN.items() if not v.strip()]
    assert not [k for k, v in FA.items() if not v.strip()]


def test_every_locale_has_a_catalog_block() -> None:
    missing = [c for c in CODES if c not in ALL]
    assert not missing, f"no catalog for {missing}"


# --------------------------------------------------------------------------- #
# Completeness (per locale)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("code", CODES)
def test_catalog_is_complete(code: str) -> None:
    source = _source()
    catalog = ALL[code]
    missing = [k for k in source if k not in catalog]
    unknown = [k for k in catalog if k not in source]
    assert not missing, f"{code}: {len(missing)} missing keys, e.g. {missing[:5]}"
    assert not unknown, f"{code}: {len(unknown)} unknown keys, e.g. {unknown[:5]}"
    assert len(catalog) == len(source) == 1125


@pytest.mark.parametrize("code", CODES)
def test_no_empty_values(code: str) -> None:
    empty = [k for k, v in ALL[code].items() if not v.strip()]
    assert not empty, f"{code}: empty values for {empty[:5]}"


@pytest.mark.parametrize("code", CODES)
def test_no_english_fallback(code: str) -> None:
    if code == "en-US":
        pytest.skip("en-US is the source catalog")
    source = _source()
    approved = SAME_AS_ENGLISH.get(code, set())
    untranslated = [
        key
        for key, value in ALL[code].items()
        if key not in approved and _looks_untranslated(value, source.get(key, ""))
    ]
    assert not untranslated, (
        f"{code}: {len(untranslated)} values are still English, "
        f"e.g. {[(k, ALL[code][k]) for k in untranslated[:5]]}"
    )


@pytest.mark.parametrize("code", CODES)
def test_placeholder_parity(code: str) -> None:
    source = _source()
    problems = []
    for key, value in ALL[code].items():
        expected = sorted(_placeholders(source.get(key, "")))
        actual = sorted(_placeholders(value))
        if expected != actual:
            problems.append((key, actual, expected))
    assert not problems, f"{code}: placeholder mismatch in {problems[:5]}"


@pytest.mark.parametrize("code", CODES)
def test_plural_suffix_markers(code: str) -> None:
    source = _source()
    for key, value in ALL[code].items():
        english = source.get(key, "")
        if key in NON_PLURAL_SUFFIX_KEYS:
            continue
        if "{s}" not in english:
            assert "{s}" not in value, f"{code}:{key} invented a plural marker"
            continue
        assert key in PLURAL_SUFFIX_KEYS
        for match in SUFFIX_RE.finditer(value):
            before = value[: match.start()].rstrip()
            # "{s}" is a suffix: it must follow a letter or a placeholder end,
            # never stand alone or follow punctuation.
            assert before and (before[-1].isalpha() or before[-1] == "}"), (
                f"{code}:{key} plural marker is not a suffix: {value!r}"
            )


# --------------------------------------------------------------------------- #
# Script and markup integrity
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("code", CODES)
def test_unicode_integrity(code: str) -> None:
    for key, value in ALL[code].items():
        assert "\ufffd" not in value, f"{code}:{key} contains U+FFFD"
        assert value == value.strip(), f"{code}:{key} has surrounding whitespace"
        assert "\n" not in value and "\r" not in value, f"{code}:{key} contains a newline"
        for char in value:
            assert unicodedata.category(char) != "Cc", (
                f"{code}:{key} contains control character {char!r}"
            )
        assert unicodedata.normalize("NFC", value) == value, (
            f"{code}:{key} is not NFC-normalised"
        )
        assert "\u200b" not in value and "\ufeff" not in value, (
            f"{code}:{key} contains a zero-width character"
        )


@pytest.mark.parametrize("code", CODES)
def test_markup_integrity(code: str) -> None:
    for key, value in ALL[code].items():
        assert value.count("{") == value.count("}"), f"{code}:{key} unbalanced braces"
        assert "<script" not in value.lower(), f"{code}:{key} contains a script tag"
        # Quotes are escaped by the writer; an unescaped double quote would
        # break the JavaScript string it lives in.
        assert not re.search(r'(?<!\\)"', value), f"{code}:{key} has an unescaped quote"


@pytest.mark.parametrize("code", sorted(RTL_CODES))
def test_rtl_locales_use_a_rtl_script(code: str) -> None:
    catalog = ALL[code]
    marker = "HEBREW" if code == "he-IL" else "ARABIC"
    count = sum(
        1
        for v in catalog.values()
        if any(marker in unicodedata.name(c, "") for c in v)
    )
    assert count > len(catalog) * 0.6, (
        f"{code}: only {count} values use {marker.title()} script"
    )


# --------------------------------------------------------------------------- #
# Kurdish
# --------------------------------------------------------------------------- #

def test_kurdish_catalogs_are_distinct() -> None:
    ir, iq = CATALOGS["ckb-IR"], CATALOGS["ckb-IQ"]
    differing = [k for k in ir if ir[k] != iq.get(k)]
    assert len(differing) >= 100, (
        f"ckb-IR and ckb-IQ share too much text ({len(differing)} differing keys); "
        "the two regional catalogs must not be copies of each other"
    )


def test_kurdish_uses_sorani_script() -> None:
    # Sorani is written with the Arabic script but uses ی/ک rather than the
    # Arabic ي/ك, plus ە ڕ ڵ ۆ ێ which Arabic does not use.
    sorani_only = set("ەڕڵۆێکگی")
    for code in ("ckb-IR", "ckb-IQ"):
        text = "".join(CATALOGS[code].values())
        assert any(ch in sorani_only for ch in text), f"{code} has no Sorani letters"
        assert "ي" not in text and "ك" not in text, (
            f"{code} uses Arabic yeh/kaf instead of Sorani ی/ک"
        )


# --------------------------------------------------------------------------- #
# Coverage report
# --------------------------------------------------------------------------- #

def test_progress_report(capsys) -> None:
    """Informational: prints the exact per-locale coverage table."""
    source = _source()
    rows = []
    for entry in REGISTRY:
        code = entry["code"]
        catalog = ALL[code]
        missing = [k for k in source if k not in catalog]
        empty = [k for k, v in catalog.items() if not v.strip()]
        translated = len(catalog) - len(empty)
        pct = translated / len(source) * 100
        rows.append((code, translated, pct, len(missing), len(empty)))
    with capsys.disabled():
        print("\nlocale   translated  pct     missing  empty")
        for code, translated, pct, missing, empty in rows:
            print(f"{code:8} {translated:10} {pct:6.1f}% {missing:8} {empty:6}")
        complete = sum(1 for r in rows if r[1] == len(source))
        print(f"\n{complete}/{len(rows)} locales complete\n")
