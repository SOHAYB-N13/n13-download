#!/usr/bin/env python3
"""Authoring helper for the locale catalogs.

The committed catalogs in ``ui/frontend/js/i18n/`` are the source of truth and
the only thing the application loads; nothing here runs at application time and
there are no runtime dependencies.  This script exists so a full 1,125-key
catalog can be authored in a compact form instead of hand-typing 1,125 key names
per locale.

Workflow for one locale:

    python tools/i18n_author.py --missing tr-TR     # ordered keys still needed
    # write i18n-work/src/tr-TR.txt: one translated value per line, in that
    # order; '#' starts a comment, blank lines are ignored.  Values are plain
    # text: backslashes and double quotes are escaped automatically, so write
    # a Windows path exactly as the user sees it (D:\\Downloads).  The file
    # is a scratch worksheet: once --apply succeeds the catalog holds the
    # text and the worksheet can be deleted.
    python tools/i18n_author.py --apply tr-TR       # validate and rewrite block
    python -m pytest tests/test_i18n_locales.py -k tr-TR

``--apply`` refuses to write anything unless the file has exactly one value per
missing key, no empty values, matching placeholders, and no value that is simply
the English text (technical terms excepted).
"""

from __future__ import annotations

import re
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
I18N = ROOT / "ui" / "frontend" / "js" / "i18n.js"
CATALOG_DIR = ROOT / "ui" / "frontend" / "js" / "i18n"
SRC_DIR = ROOT / "i18n-work" / "src"

VALUE_RE = re.compile(r'"((?:[^"\\]|\\.)*)"\s*:\s*"((?:[^"\\]|\\.)*)"')
PLACEHOLDER_RE = re.compile(r"\{([^}]+)\}")
NUMERIC_RE = re.compile(r"[\d\s.,:/·%–\-]*(?:[KMGT]B/s[\d\s.,:/·%–\-]*)*")

TECHNICAL_TERMS = {
    "N13", "Chrome", "Edge", "Windows", "JSON", "MD5", "SHA-256", "SSL", "MIME",
    "URL", "URLs", "HTTP", "HTTPS", "SSRF", "Proxy", "Token", "Host", "Server",
    "Threads", "SmartOptimizer", "dldm", "English", "فارسی", "Live", "ETA",
    "Ctrl", "User", "agent", "Agent", "ID", "API", "CPU", "GPU", "IP", "TCP",
    "UDP", "DNS", "CDN", "Cookie", "Cookies", "Smart",
}


from i18n_allowlist import SAME_OK  # noqa: E402  (sibling module)


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def registry() -> list[str]:
    text = read(I18N)
    block = text[text.index("locales: ["):]
    block = block[: block.index("],")]
    return re.findall(r'code:\s*"([^"]+)"', block)


def source() -> dict[str, str]:
    text = read(I18N)
    return {k: v for k, v in VALUE_RE.findall(text[text.index('"en-US": {'): text.index('"fa-IR": {')])}


def legacy(code: str) -> dict[str, str]:
    text = read(I18N)
    if code == "en-US":
        return source()
    start = text.index('"fa-IR": {')
    return {k: v for k, v in VALUE_RE.findall(text[start: text.index("\n  },", start)])}


def catalog_path(code: str) -> Path | None:
    for path in sorted(CATALOG_DIR.glob("catalogs-*.js")):
        if f'I18N.registerLocale("{code}"' in read(path):
            return path
    return None


def catalog(code: str) -> dict[str, str]:
    path = catalog_path(code)
    if path is None:
        return legacy(code)
    text = read(path)
    start = text.index(f'I18N.registerLocale("{code}"')
    end = text.index("\n});", start)
    return {k: v for k, v in VALUE_RE.findall(text[start:end])}


def placeholders(value: str) -> list[str]:
    return [p for p in PLACEHOLDER_RE.findall(value) if p != "s"]


def authored_values(code: str) -> list[str]:
    path = SRC_DIR / f"{code}.txt"
    if not path.exists():
        return []
    out = []
    for line in read(path).splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def validate(code: str, missing: list[str], values: list[str]) -> list[str]:
    src = source()
    problems: list[str] = []
    if len(values) != len(missing):
        return [f"{len(values)} values for {len(missing)} missing keys"]
    for key, value in zip(missing, values):
        english = src[key]
        if not value.strip():
            problems.append(f"{key}: empty")
            continue
        if sorted(placeholders(value)) != sorted(placeholders(english)):
            problems.append(f"{key}: placeholders {placeholders(value)} != {placeholders(english)}")
        if (
            value == english
            and key not in SAME_OK.get(code, set())
            and english not in TECHNICAL_TERMS
            and not NUMERIC_RE.fullmatch(english)
            and any(ch.isalpha() for ch in PLACEHOLDER_RE.sub("", value))
        ):
            problems.append(f"{key}: still English ({english!r})")
        if "\ufffd" in value or unicodedata.normalize("NFC", value) != value:
            problems.append(f"{key}: malformed Unicode")
        if value.count("{") != value.count("}"):
            problems.append(f"{key}: unbalanced braces")
    return problems


def escape_js_value(value: str) -> str:
    """Encode a plain worksheet value for a double-quoted JavaScript string.

    Backslashes must be escaped first: ``D:\\Downloads`` written as plain text
    would otherwise become ``D:Downloads`` (the JS parser treats ``\\D`` as an
    unknown escape and drops the slash).  Quotes are escaped after that.
    """
    return value.replace("\\", "\\\\").replace('"', '\\"')


def apply(code: str) -> None:
    src = source()
    current = catalog(code)
    missing = [k for k in src if k not in current]
    values = authored_values(code)
    problems = validate(code, missing, values)
    if problems:
        print(f"{code}: {len(problems)} problem(s), nothing written")
        for problem in problems[:20]:
            print("   ", problem)
        raise SystemExit(1)

    merged = {**current, **dict(zip(missing, values))}
    newly_authored = set(missing)
    path = catalog_path(code)
    if path is None:
        raise SystemExit(f"{code}: no catalog module found")
    text = read(path)
    start = text.index(f'I18N.registerLocale("{code}"')
    end = text.index("\n});", start) + len("\n});")
    lines = [f'I18N.registerLocale("{code}", {{']
    for key in src:
        # Existing catalog values are already raw JS source (their backslashes
        # and quotes were escaped when the block was first written); only the
        # worksheet values are plain text and need encoding.  Encoding current
        # values again would double every backslash on a no-op re-apply.
        value = escape_js_value(merged[key]) if key in newly_authored else merged[key]
        lines.append(f'  "{key}": "{value}",')
    lines.append("});")
    path.write_text(text[:start] + "\n".join(lines) + text[end:], encoding="utf-8")
    print(f"{code}: wrote {len(merged)}/{len(src)} keys to {path.name}")


def main(argv: list[str]) -> None:
    if not argv:
        print(__doc__)
        raise SystemExit(2)
    if argv[0] == "--missing":
        code = argv[1]
        src = source()
        current = catalog(code)
        for index, key in enumerate(k for k in src if k not in current):
            print(f"{index:04d} {key} :: {src[key]}")
        return
    if argv[0] == "--status":
        src = source()
        for code in registry():
            cat = catalog(code)
            print(f"{code:8} {len(cat):4}/{len(src)}")
        return
    if argv[0] == "--apply":
        for code in argv[1:]:
            apply(code)
        return
    print(__doc__)
    raise SystemExit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
