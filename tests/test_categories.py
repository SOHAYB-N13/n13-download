"""Download classification, category folder routing, and legacy compatibility."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import AppConfig
from core.analyzer import (
    CATEGORY_ORDER,
    DEFAULT_CATEGORY_EXTENSIONS,
    detect_category,
    normalize_category,
)
from ui.common import DownloadRequest, TaskManager


class CategoryDetectionTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(detect_category("movie.mp4"), "Videos")
        self.assertEqual(detect_category("song.flac"), "Audio")
        self.assertEqual(detect_category("photo.jpg"), "Images")
        self.assertEqual(detect_category("doc.pdf"), "Documents")
        self.assertEqual(detect_category("archive.zip"), "Archives")
        self.assertEqual(detect_category("setup.exe"), "Other")
        self.assertEqual(detect_category("weird.bin"), "Other")
        self.assertEqual(detect_category("noextension"), "Other")

    def test_every_requested_example_extension(self):
        examples = {
            "Images": ["jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "tiff", "ico"],
            "Videos": ["mp4", "mkv", "avi", "mov", "webm", "m4v"],
            "Audio": ["mp3", "wav", "flac", "aac", "ogg", "m4a"],
            "Documents": ["pdf", "docx", "doc", "xlsx", "xls", "pptx", "ppt",
                          "txt", "rtf", "epub"],
            "Archives": ["zip", "rar", "7z", "tar", "gz", "bz2", "xz"],
        }
        for category, extensions in examples.items():
            for ext in extensions:
                self.assertEqual(detect_category(f"download.{ext}"), category, msg=ext)

    def test_content_type_fallback(self):
        self.assertEqual(detect_category("file", "video/mp4"), "Videos")
        self.assertEqual(detect_category("file", "audio/ogg"), "Audio")
        self.assertEqual(detect_category("file", "image/png"), "Images")
        self.assertEqual(detect_category("file", "application/pdf"), "Documents")
        self.assertEqual(detect_category("file", "application/zip"), "Archives")
        self.assertEqual(detect_category("file", "application/unknown-thing"), "Other")
        self.assertEqual(detect_category("file", ""), "Other")

    def test_extension_takes_priority_over_mime(self):
        self.assertEqual(detect_category("photo.jpg", "application/octet-stream"), "Images")
        self.assertEqual(detect_category("movie.mp4", "audio/mpeg"), "Videos")

    def test_custom_extension_map(self):
        custom = {"Videos": ["customv"], "Music": ["myext"]}
        self.assertEqual(detect_category("x.customv", ext_map=custom), "Videos")
        self.assertEqual(detect_category("x.myext", ext_map=custom), "Audio")
        # Defaults still apply for unmapped extensions.
        self.assertEqual(detect_category("movie.mp4", ext_map=custom), "Videos")
        self.assertEqual(detect_category("doc.pdf", ext_map=custom), "Documents")

    def test_unknown_custom_extension_falls_into_other(self):
        custom = {"Videos": ["customv"]}
        self.assertEqual(detect_category("x.unknown", ext_map=custom), "Other")

    def test_vocabulary_and_legacy_aliases(self):
        self.assertEqual(CATEGORY_ORDER,
                         ["Images", "Videos", "Audio", "Documents", "Archives", "Other"])
        self.assertEqual(sorted(DEFAULT_CATEGORY_EXTENSIONS.keys()), sorted(CATEGORY_ORDER))
        self.assertEqual(normalize_category("Music"), "Audio")
        self.assertEqual(normalize_category("Programs"), "Other")
        self.assertEqual(normalize_category("General"), "Other")
        self.assertEqual(normalize_category(""), "Other")
        self.assertEqual(normalize_category("Documents"), "Documents")


class DirectoryRoutingTest(unittest.TestCase):
    def test_resolve_category_dir(self):
        cfg = AppConfig()
        cfg.download_dir = "C:/Downloads"
        base = cfg.download_dir
        for cat in CATEGORY_ORDER:
            self.assertEqual(cfg.resolve_category_dir(cat, base),
                             os.path.join(base, cat), msg=cat)
        # Legacy stored categories route to the current folder vocabulary.
        self.assertEqual(cfg.resolve_category_dir("Music", base),
                         os.path.join(base, "Audio"))
        self.assertEqual(cfg.resolve_category_dir("Programs", base),
                         os.path.join(base, "Other"))
        # General / empty fall back to base.
        self.assertEqual(cfg.resolve_category_dir("General", base), base)
        self.assertEqual(cfg.resolve_category_dir("", base), base)

    def test_explicit_overrides_win(self):
        cfg = AppConfig()
        base = cfg.download_dir = "C:/Downloads"
        cfg.category_dirs = {
            "Videos": "D:/Media/Videos",
            "Audio": "D:/Media/Audio",
            "Other": "D:/Media/Other",
        }
        self.assertEqual(cfg.resolve_category_dir("Videos", base), "D:/Media/Videos")
        self.assertEqual(cfg.resolve_category_dir("Audio", base), "D:/Media/Audio")
        self.assertEqual(cfg.resolve_category_dir("Other", base), "D:/Media/Other")

    def test_legacy_override_keys_are_still_respected(self):
        cfg = AppConfig()
        base = cfg.download_dir = "C:/Downloads"
        cfg.category_dirs = {"Music": "D:/Legacy/Music", "Programs": "D:/Legacy/Programs"}
        self.assertEqual(cfg.resolve_category_dir("Audio", base), "D:/Legacy/Music")
        self.assertEqual(cfg.resolve_category_dir("Music", base), "D:/Legacy/Music")
        self.assertEqual(cfg.resolve_category_dir("Other", base), "D:/Legacy/Programs")
        self.assertEqual(cfg.resolve_category_dir("Programs", base), "D:/Legacy/Programs")
        # A current key wins when both the current and legacy keys exist.
        cfg.category_dirs["Audio"] = "D:/New/Audio"
        self.assertEqual(cfg.resolve_category_dir("Audio", base), "D:/New/Audio")

    def test_resolve_category_dir_rejects_unsafe_names(self):
        cfg = AppConfig()
        base = cfg.download_dir = "C:/Downloads"
        # Traversal / separators / Windows-invalid characters never escape base.
        for bad in ("../evil", "a/b", "a\\b", "a:b", "a*b", "..", ".", ""):
            self.assertEqual(cfg.resolve_category_dir(bad, base), base, msg=bad)
        # Custom safe names still route.
        self.assertEqual(cfg.resolve_category_dir("Compressed", base),
                         os.path.join(base, "Compressed"))

    def test_resolve_category_dir_never_nests_the_same_category(self):
        cfg = AppConfig()
        base = "C:/Downloads/Videos"
        self.assertEqual(cfg.resolve_category_dir("Videos", base), base)
        self.assertEqual(cfg.resolve_category_dir("videos", base), base)
        self.assertEqual(cfg.resolve_category_dir("Audio", base),
                         os.path.join(base, "Audio"))

    def test_serialization_preserves_dict(self):
        cfg = AppConfig()
        cfg.category_dirs = {"Videos": "D:/V", "Music": "D:/M"}
        cfg.category_extensions = {"Videos": ["mp4", "mkv"]}
        d = cfg.to_dict()
        cfg2 = AppConfig.from_dict(d)
        self.assertEqual(cfg2.category_dirs, {"Videos": "D:/V", "Music": "D:/M"})
        self.assertEqual(cfg2.category_extensions, {"Videos": ["mp4", "mkv"]})


class QueueCategoryTest(unittest.TestCase):
    def test_auto_categorize_on_add(self):
        tmp = Path(tempfile.mkdtemp())
        cfg = AppConfig()
        cfg.download_dir = str(tmp)
        cfg.auto_categorize = True
        from ui.legacy import LegacyDownloadRunner
        from core.session import SessionManager
        m = TaskManager(LegacyDownloadRunner(cfg, SessionManager(cfg), log=lambda *a, **k: None),
                        tmp, max_concurrent=1, config=cfg)
        tid = m.add(DownloadRequest(url="https://x/movie.mp4", directory=str(tmp)),
                    autostart=False)
        self.assertEqual(m.get(tid).category, "Videos")
        tid2 = m.add(DownloadRequest(url="https://x/app.exe", directory=str(tmp)),
                     autostart=False)
        self.assertEqual(m.get(tid2).category, "Other")
        # Explicit category wins.
        tid3 = m.add(DownloadRequest(url="https://x/thing.exe", directory=str(tmp),
                                     category="Documents"), autostart=False)
        self.assertEqual(m.get(tid3).category, "Documents")
        m.close()

    def test_auto_categorize_disabled(self):
        tmp = Path(tempfile.mkdtemp())
        cfg = AppConfig()
        cfg.download_dir = str(tmp)
        cfg.auto_categorize = False
        from ui.legacy import LegacyDownloadRunner
        from core.session import SessionManager
        m = TaskManager(LegacyDownloadRunner(cfg, SessionManager(cfg), log=lambda *a, **k: None),
                        tmp, max_concurrent=1, config=cfg)
        tid = m.add(DownloadRequest(url="https://x/movie.mp4", directory=str(tmp)),
                    autostart=False)
        self.assertEqual(m.get(tid).category, "Other")
        m.close()


if __name__ == "__main__":
    unittest.main()
