"""Icon generator outputs and theme-aware icon wiring."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.app_icons import THEME_IDS, apply_window_icon, normalize_theme, theme_icon_path

ROOT = Path(__file__).resolve().parent.parent


class IconAssetTest(unittest.TestCase):
    def test_all_eight_theme_variants_exist(self):
        self.assertEqual(len(THEME_IDS), 8)
        for theme in THEME_IDS:
            ico = theme_icon_path(theme)
            png = theme_icon_path(theme, png=True)
            self.assertIsNotNone(ico, theme)
            self.assertIsNotNone(png, theme)
            self.assertEqual(ico.name, f"n13-{theme}.ico")
            self.assertEqual(png.name, f"n13-{theme}-256.png")
            with Image.open(png) as img:
                self.assertEqual(img.size, (256, 256), theme)
            with Image.open(ico) as img:
                self.assertGreaterEqual(img.size[0], 256, theme)

    def test_default_and_extension_assets_use_the_new_mark(self):
        default_icon = ROOT / "assets" / "icons" / "icon-128.png"
        self.assertTrue(default_icon.is_file())
        for rel in (
            "assets/icon.ico",
            "assets/icon.png",
            "assets/icons/icon-16.png",
            "ui/frontend/brand.png",
            "ui/frontend/favicon.png",
            "extension/icon128.png",
            "chrome_extension/icon128.png",
        ):
            self.assertTrue((ROOT / rel).is_file(), rel)
        self.assertEqual(default_icon.read_bytes(), (ROOT / "extension" / "icon128.png").read_bytes())
        self.assertEqual(default_icon.read_bytes(), (ROOT / "chrome_extension" / "icon128.png").read_bytes())
        with Image.open(ROOT / "assets" / "icon.png") as img:
            self.assertEqual(img.size, (1024, 1024))

    def test_generator_palettes_match_the_theme_stylesheet(self):
        from tools.make_icon import THEMES

        css = (ROOT / "ui" / "frontend" / "css" / "themes.css").read_text(encoding="utf-8")
        self.assertEqual(set(THEMES.keys()), set(THEME_IDS))
        for theme, palette in THEMES.items():
            self.assertIn(palette["bg_app"].lower(), css.lower(), theme)
            self.assertIn(palette["accent"].lower(), css.lower(), theme)
            self.assertIn(palette["accent_hi"].lower(), css.lower(), theme)

    def test_brand_mark_is_inline_and_theme_token_driven(self):
        html = (ROOT / "ui" / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn('symbol id="n13-mark"', html)
        self.assertIn('<use href="#n13-mark">', html)
        self.assertIn('id="n13-serif-ink"', html)
        self.assertIn("font-family=\"'Times New Roman', 'Liberation Serif', Georgia, serif\"", html)
        self.assertIn('>N13</text>', html)
        self.assertIn('role="img" aria-label="N13"', html)
        self.assertIn("<span>Download Manager</span>", html)
        self.assertNotIn("<strong>N13</strong>", html)
        self.assertNotIn('src="brand.png"', html)

    def test_theme_normalization_and_safe_window_helper(self):
        self.assertEqual(normalize_theme("dark"), "crimson")
        self.assertEqual(normalize_theme("light"), "arctic")
        self.assertEqual(normalize_theme("unknown"), "crimson")
        self.assertEqual(normalize_theme("Midnight"), "midnight")
        self.assertFalse(apply_window_icon(None, "crimson"))
        self.assertFalse(apply_window_icon(object(), "crimson"))

    def test_tray_accepts_theme_switches_without_raising(self):
        from core import tray as tray_mod

        tray = tray_mod.SystemTray()
        tray.set_theme("arctic")
        self.assertEqual(tray._theme, "arctic")
        tray.set_theme("not-a-theme")
        self.assertEqual(tray._theme, "crimson")
        if tray_mod.HAVE_WIN32:
            self.assertTrue(tray._load_tray_icon("arctic"))
            self.assertTrue(tray._load_tray_icon("ivory"))
