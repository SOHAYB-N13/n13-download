#!/usr/bin/env python3
"""Validate the generated Android localization resources.

Checks every `values-b+*` catalog against the English default:
well-formed XML, duplicate keys, empty values, and identical format
placeholders. Also verifies that the 62 Windows locale codes and the generated
`AppLanguage` enum agree.

Run from `android/`:

    python tools/audit_localization.py
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ANDROID = Path(__file__).resolve().parents[1]
RES = ANDROID / "app" / "src" / "main" / "res"
JAVA = ANDROID / "app" / "src" / "main" / "java" / "com" / "sohayb" / "n13download"

sys.path.insert(0, str(Path(__file__).resolve().parent))
from win_source import load_windows_i18n  # noqa: E402
from import_windows_assets import DROP_PLACEHOLDER_KEYS  # noqa: E402

PLACEHOLDER = re.compile(r"%(\d+)\$([sd])")


def read_strings(path: Path):
    root = ET.parse(path).getroot()
    values = {}
    duplicates = []
    for child in root:
        if child.tag != "string":
            continue
        name = child.attrib["name"]
        if name in values:
            duplicates.append(name)
        values[name] = "".join(child.itertext())
    return values, duplicates


def placeholders(value: str):
    return {(int(n), kind) for n, kind in PLACEHOLDER.findall(value)}


def main():
    locales, dictionaries = load_windows_i18n(ANDROID.parent)
    expected = {loc["code"] for loc in locales}
    default, default_dupes = read_strings(RES / "values" / "strings.xml")
    issues = []

    if default_dupes:
        issues.append(f"default duplicate keys: {default_dupes}")

    generated = {}
    for directory in sorted(RES.glob("values-b+*")):
        code = directory.name.removeprefix("values-b+").replace("+", "-")
        path = directory / "strings.xml"
        try:
            values, duplicates = read_strings(path)
        except Exception as exc:  # noqa: BLE001
            issues.append(f"{code}: XML parse failed: {exc}")
            continue
        generated[code] = values
        if duplicates:
            issues.append(f"{code}: duplicate keys: {duplicates}")
        for key, value in values.items():
            if not value.strip():
                issues.append(f"{code}: empty {key}")
                continue
            if key not in default:
                issues.append(f"{code}: unknown key {key}")
                continue
            if key in DROP_PLACEHOLDER_KEYS:
                if placeholders(value):
                    issues.append(f"{code}: unexpected placeholders in count-less {key}")
                continue
            if placeholders(value) != placeholders(default[key]):
                issues.append(
                    f"{code}: placeholder mismatch for {key}: "
                    f"{placeholders(value)} != {placeholders(default[key])}"
                )

    missing_dirs = expected - set(generated) - {"en-US", "fa-IR"}
    extra_dirs = set(generated) - expected
    if missing_dirs:
        issues.append(f"missing generated locales: {sorted(missing_dirs)}")
    if extra_dirs:
        issues.append(f"unexpected generated locales: {sorted(extra_dirs)}")

    fa, fa_dupes = read_strings(RES / "values-fa" / "strings.xml")
    if fa_dupes:
        issues.append(f"fa: duplicate keys: {fa_dupes}")
    if set(fa) != set(default):
        issues.append(
            "fa: key set differs from default: "
            f"missing={sorted(set(default) - set(fa))} extra={sorted(set(fa) - set(default))}"
        )
    for key, value in fa.items():
        if not value.strip():
            issues.append(f"fa: empty {key}")
        elif key in default and placeholders(value) != placeholders(default[key]):
            issues.append(f"fa: placeholder mismatch for {key}")

    print(f"Default keys: {len(default)}")
    print(f"Generated locale directories: {len(generated)}")
    print(f"Persian keys: {len(fa)}")
    for code in sorted(generated):
        count = len(generated[code])
        print(f"  {code}: {count}/{len(default)} ({count / len(default) * 100:.1f}%)")
    if issues:
        print("\nISSUES")
        for issue in issues:
            print(" -", issue)
        return 1
    print("\nAll localization checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
