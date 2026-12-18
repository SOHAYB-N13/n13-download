# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for N13 Download Manager (one-dir Windows bundle)."""

import os

from PyInstaller.building.api import COLLECT, EXE, PYZ
from PyInstaller.building.build_main import Analysis
from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)

# The spec lives in build/; project root is one level up.
ROOT = os.path.abspath(os.path.dirname(SPECPATH))  # noqa: F821  # SPECPATH is injected by PyInstaller

VERSION_PATH = os.path.join(ROOT, "build", "version.txt")
VERSION = "1.0.0"
if os.path.exists(VERSION_PATH):
    with open(VERSION_PATH, "r", encoding="utf-8") as _vf:
        VERSION = _vf.read().strip() or VERSION

# Parse into four numeric components for Windows VERSIONINFO.
_version_parts = [int(x) for x in VERSION.split(".")]
while len(_version_parts) < 4:
    _version_parts.append(0)
FILEVERS = tuple(_version_parts[:4])

block_cipher = None

# One-click Chrome extension installer: UI automation packages.  Their COM
# typelib bindings (comtypes.gen, including the pre-generated
# UIAutomationClient) and pywinauto's backend modules must be bundled
# explicitly — there are no PyInstaller hooks for them.
#
# collect_all is deliberately NOT used: it copies every package file,
# including test suites and raw .py sources, into the installed bundle.  We
# collect only runtime code (PYZ) plus non-Python runtime data (uiautomation's
# native DLLs, COM type libraries).  Development-only test packages are
# excluded below.
_DEV_ONLY = (
    "comtypes.test",
    "pywinauto.tests",
    "pywinauto.linux",
)


def _runtime_submodules(package: str):
    return collect_submodules(
        package,
        filter=lambda name: not any(
            name == dev or name.startswith(dev + ".") for dev in _DEV_ONLY
        ),
    )


def _runtime_data(package: str):
    return [
        entry for entry in collect_data_files(package, include_py_files=False)
        if "\\test\\" not in entry[0].lower()
        and "\\tests\\" not in entry[0].lower()
        and ".dist-info" not in entry[0].lower()
    ]


def _extension_datas():
    """Bundle the public extension while excluding local credential/config files."""
    source = os.path.join(ROOT, "extension")
    datas = []
    for dirpath, _dirnames, filenames in os.walk(source):
        for filename in sorted(filenames):
            lowered = filename.lower()
            if lowered == "token.json" or lowered.endswith(".token.json"):
                continue
            full = os.path.join(dirpath, filename)
            relative = os.path.relpath(full, source).replace(os.sep, "/")
            # PyInstaller's second tuple item is the destination *directory*,
            # not the destination filename.  Using the complete relative path
            # here created directories named background.js/, manifest.json/,
            # etc. in the installed bundle, so extension installation failed
            # with "manifest.json missing" at stage 1.
            parent = os.path.dirname(relative)
            destination = "extension/" + parent if parent else "extension"
            datas.append((full, destination))
    return datas


_comtypes_d = _runtime_data("comtypes")
_comtypes_b = collect_dynamic_libs("comtypes")
_comtypes_h = _runtime_submodules("comtypes")
_pywinauto_d = _runtime_data("pywinauto")
_pywinauto_b = collect_dynamic_libs("pywinauto")
_pywinauto_h = _runtime_submodules("pywinauto")
_uiauto_d = _runtime_data("uiautomation")
_uiauto_b = collect_dynamic_libs("uiautomation")
_uiauto_h = _runtime_submodules("uiautomation")

a = Analysis(
    [os.path.join(ROOT, "build", "n13_entry.py")],
    pathex=[ROOT],
    binaries=_comtypes_b + _pywinauto_b + _uiauto_b,
    datas=[
        (os.path.join(ROOT, "ui", "frontend"), "ui/frontend"),
        (os.path.join(ROOT, "assets", "icon.ico"), "assets"),
        (os.path.join(ROOT, "assets", "icon.png"), "assets"),
        (os.path.join(ROOT, "assets", "icons", "themes"), "assets/icons/themes"),
    ] + _extension_datas() + _comtypes_d + _pywinauto_d + _uiauto_d,
    hiddenimports=[
        # Lazy imports used by the GUI / API
        "core.analyzer",
        "core.probe",
        "core.throttle",
        "core.tray",
        "core.clipboard",
        "core.scheduler",
        "core.scheduled",
        "core.rules",
        "core.startup",
        "batch.pattern",
        "batch.sources",
        # UI file dialogs + clipboard monitor
        "tkinter",
        "tkinter.filedialog",
        # Optional runtime deps
        "psutil",
        # Windows tray
        "win32api",
        "win32con",
        "win32gui",
        # pythonnet / pywebview bridge
        "clr",
        # One-click Chrome extension installer (Windows UI automation)
        "browser.extension_locator",
        "browser.windows_ui",
        "browser.chrome_automation",
        "browser.extension_installer",
        # Browser integration launched from the frozen entry point
        "browser.native_host",
        "browser.dldm_handler",
        "uiautomation",
        "comtypes",
        "comtypes.gen.UIAutomationClient",
        "pywinauto",
    ] + _comtypes_h + _pywinauto_h + _uiauto_h,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tests",
        # Development-only test packages pulled in by the UI-automation deps.
        "comtypes.test",
        "pywinauto.tests",
        "pywinauto.linux",
        "matplotlib",
        "numpy",
        "pandas",
        "tkinter.test",
        # Optional browser-cookie integration and its heavy transitive deps.
        "browser_cookie3",
        "wmi",
        "Cryptodome",
        "lz4",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="N13",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    icon=os.path.join(ROOT, "assets", "icon.ico"),
    version=os.path.join(ROOT, "build", "version_info.txt"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="N13",
)
