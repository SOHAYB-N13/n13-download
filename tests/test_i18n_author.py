"""Regression tests for the catalog authoring helper.

The helper writes worksheet values into a double-quoted JavaScript string.  A
plain Windows path with single backslashes used to be written verbatim, so the
JavaScript parser consumed ``\\D`` / ``\\f`` as escapes and dropped or mangled
the path.  These tests pin the plain-text contract: backslashes, double quotes,
Unicode and placeholders must round-trip unchanged.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import i18n_author as author  # noqa: E402

VALUE_LINE = re.compile(r'"([^"]+)": "((?:[^"\\]|\\.)*)"')


def test_escape_js_value_round_trips() -> None:
    values = [
        r"C:\Users\N13\Downloads\file.zip",
        'He said "hello"',
        "مسیر دانلود فایل",
        "{n} files in {dir}",
        'back\\slash and "double" quotes',
    ]
    for value in values:
        encoded = author.escape_js_value(value)
        assert json.loads(f'"{encoded}"') == value


def test_apply_preserves_plain_text_values(tmp_path, monkeypatch) -> None:
    i18n = tmp_path / "i18n.js"
    i18n.write_text(
        'const I18N = {\n'
        '  locales: [{ code: "en-US" }, { code: "xx-XX" }],\n'
        '  dict: {\n'
        '    "en-US": {\n'
        '      "k1": "Existing",\n'
        '      "k2": "Quote",\n'
        '      "k3": "{n} files in {dir}",\n'
        '      "k4": "Backslash",\n'
        '    },\n'
        '    "fa-IR": { "k1": "موجود" },\n'
        '  },\n'
        '};\n',
        encoding="utf-8",
    )
    catalog_dir = tmp_path / "catalogs"
    catalog_dir.mkdir()
    catalog = catalog_dir / "catalogs-test.js"
    catalog.write_text(
        '/* global I18N */\n'
        'I18N.registerLocale("xx-XX", {\n'
        '  "k1": "C:\\\\Old\\\\path",\n'
        '});\n',
        encoding="utf-8",
    )
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "xx-XX.txt").write_text(
        'C:\\Users\\N13\\Downloads\\"quoted" file.zip\n'
        "مسیر دانلود {n} فایل در {dir}\n"
        'back\\slash and "quote"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(author, "I18N", i18n)
    monkeypatch.setattr(author, "CATALOG_DIR", catalog_dir)
    monkeypatch.setattr(author, "SRC_DIR", src_dir)
    author.apply("xx-XX")

    text = catalog.read_text(encoding="utf-8")
    values = {
        key: json.loads(f'"{raw}"') for key, raw in VALUE_LINE.findall(text)
    }
    assert values["k1"] == "C:\\Old\\path"
    assert values["k2"] == 'C:\\Users\\N13\\Downloads\\"quoted" file.zip'
    assert values["k3"] == "مسیر دانلود {n} فایل در {dir}"
    assert values["k4"] == 'back\\slash and "quote"'
    assert "{n}" in values["k3"] and "{dir}" in values["k3"]

    # apply() rewrites the block in source-key order, not worksheet order.
    keys = re.findall(r'^\s*"([^"]+)":', text, re.M)
    assert keys == ["k1", "k2", "k3", "k4"]

    # A no-op re-apply (no worksheet, nothing missing) must not double-escape
    # the values that are already raw JS source.
    (src_dir / "xx-XX.txt").unlink()
    author.apply("xx-XX")
    text_again = catalog.read_text(encoding="utf-8")
    values_again = {
        key: json.loads(f'"{raw}"') for key, raw in VALUE_LINE.findall(text_again)
    }
    assert values_again == values
