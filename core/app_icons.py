"""Theme-aware N13 icon helpers for the Windows shell surfaces.

The frontend logo is an inline SVG that reads the CSS palette directly.  Native
surfaces cannot read CSS, so the generator in ``tools/make_icon.py`` renders one
multi-resolution ``.ico`` per theme under ``assets/icons/themes/``.  This module
resolves the active theme's file and applies it to the native window and tray
where Windows supports doing so.

The executable/installer icon is embedded at build time and is static; it is
not changed by a theme switch.  The window icon, taskbar icon and tray icon are
updated at runtime from the active theme's file.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Iterable, Optional

THEME_IDS = (
    "obsidian", "crimson", "midnight", "evergreen",
    "noir", "titanium", "arctic", "ivory",
)
DEFAULT_THEME = "crimson"
_LEGACY = {"dark": "crimson", "light": "arctic"}

_KEEP_ICON_HANDLES: list = []


def normalize_theme(value: object) -> str:
    """Map stored/legacy theme values onto a generated icon theme id."""
    raw = str(value or "").strip().lower()
    raw = _LEGACY.get(raw, raw)
    return raw if raw in THEME_IDS else DEFAULT_THEME


def assets_root() -> Path:
    """Directory containing the bundled assets (frozen build or source tree)."""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass))
    candidates.append(Path(__file__).resolve().parent.parent)
    for base in candidates:
        if (base / "assets").is_dir():
            return base / "assets"
    return Path(__file__).resolve().parent.parent / "assets"


def theme_icon_path(theme: object, *, png: bool = False) -> Optional[Path]:
    """Return the existing icon file for *theme*, or the default fallback."""
    root = assets_root()
    ident = normalize_theme(theme)
    name = f"n13-{ident}-256.png" if png else f"n13-{ident}.ico"
    candidate = root / "icons" / "themes" / name
    if candidate.is_file():
        return candidate
    fallback = root / ("icon.png" if png else "icon.ico")
    return fallback if fallback.is_file() else None


def _window_hwnd(window) -> int:
    native = getattr(window, "native", None)
    if native is None:
        return 0
    handle = getattr(native, "Handle", None)
    if handle is None:
        return 0
    for getter in ("ToInt64", "ToInt32"):
        try:
            return int(getattr(handle, getter)())
        except Exception:
            pass
    try:
        return int(handle)
    except Exception:
        return 0


def apply_window_icon(window, theme: object) -> bool:
    """Set the live WinForms window's small/big icon from the theme file.

    Best-effort and Windows-only: pywebview exposes the native form as
    ``window.native`` once the GUI is running.  Returns True only when an icon
    was actually loaded and sent to the window.
    """
    if os.name != "nt" or window is None:
        return False
    hwnd = _window_hwnd(window)
    if not hwnd:
        return False
    path = theme_icon_path(theme)
    if path is None:
        return False

    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t

        image_icon = 1
        lr_loadfromfile = 0x00000010
        wm_seticon = 0x0080
        icon_small = 0
        icon_big = 1
        sm_cxsmicon, sm_cysmicon = 49, 50
        sm_cxicon, sm_cyicon = 11, 12
        sx = user32.GetSystemMetrics(sm_cxsmicon) or 16
        sy = user32.GetSystemMetrics(sm_cysmicon) or 16
        bx = user32.GetSystemMetrics(sm_cxicon) or 32
        by = user32.GetSystemMetrics(sm_cyicon) or 32

        applied = False
        for size_x, size_y, kind in ((sx, sy, icon_small), (bx, by, icon_big)):
            handle = user32.LoadImageW(
                None, str(path), image_icon, size_x, size_y, lr_loadfromfile
            )
            if not handle:
                continue
            user32.SendMessageW(hwnd, wm_seticon, kind, handle)
            _KEEP_ICON_HANDLES.append(handle)
            applied = True
        # Keep the handle list bounded; theme switches are rare and the latest
        # icons remain owned by the window after WM_SETICON.
        if len(_KEEP_ICON_HANDLES) > 32:
            del _KEEP_ICON_HANDLES[:-32]
        return applied
    except Exception:
        return False


def iter_theme_icons() -> Iterable[tuple[str, Optional[Path], Optional[Path]]]:
    """Yield ``(theme, ico_path, png_path)`` for all eight generated variants."""
    for theme in THEME_IDS:
        yield theme, theme_icon_path(theme), theme_icon_path(theme, png=True)
