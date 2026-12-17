"""Generate build/version.txt and build/version_info.txt from core/version.py.

This keeps a single source of truth for the application version while still
providing the files PyInstaller and Inno Setup need at build time.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def get_version() -> str:
    version_file = ROOT / "core" / "version.py"
    text = version_file.read_text(encoding="utf-8")
    match = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise RuntimeError("VERSION not found in core/version.py")
    return match.group(1)


def version_tuple(version: str) -> tuple[int, int, int, int]:
    parts = [int(x) for x in version.split(".")]
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts[:4])


def write_version_txt(version: str) -> None:
    (ROOT / "build" / "version.txt").write_text(version + "\n", encoding="utf-8")


def write_version_info(version: str) -> None:
    v = version_tuple(version)
    content = f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={v},
    prodvers={v},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo(
      [
      StringTable(
        '040904B0',
        [StringStruct('CompanyName', 'N13'),
        StringStruct('FileDescription', 'N13 Download Manager'),
        StringStruct('FileVersion', '{version}.0'),
        StringStruct('InternalName', 'N13'),
        StringStruct('LegalCopyright', 'Copyright (c) 2026 N13'),
        StringStruct('OriginalFilename', 'N13.exe'),
        StringStruct('ProductName', 'N13 Download Manager'),
        StringStruct('ProductVersion', '{version}.0')])
      ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
    (ROOT / "build" / "version_info.txt").write_text(content, encoding="utf-8")


def main() -> int:
    version = get_version()
    write_version_txt(version)
    write_version_info(version)
    print(f"Generated version files for {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
