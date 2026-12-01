"""Download file lifecycle: cancel/remove, re-download, restart and cleanup.

These tests pin the failure the user reported:

* a direct-layout download writes its partial bytes into the *destination* file
  and keeps a ``.dlstate`` sidecar; removing the task used to delete only the
  sidecar, leaving a partial ``file.bin`` behind;
* the next download of the same URL then saw ``file.bin`` and saved itself as
  ``file (1).bin``, inheriting nothing but leaving the orphan in place.

They are deliberately end-to-end (real TaskManager + real HTTP server) where
the lifecycle is concerned, and use a fake on-disk family where the startup
sweep's safety rules are the subject.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import AppConfig
from core.session import SessionManager
from core.store import TaskStore
from tests.helpers import DATA, RangeHandler, TestServer
from ui.common import DownloadRequest, TaskManager
from ui.legacy import LegacyDownloadRunner

SOURCE_SHA = hashlib.sha256(DATA).hexdigest()


def _cfg() -> AppConfig:
    cfg = AppConfig()
    cfg.block_private_urls = False
    cfg.connection_mode = "manual"
    cfg.num_threads = 4
    cfg.verify_size = True
    cfg.chunk_size = 256 * 1024
    cfg.max_speed_bps = 0
    cfg.max_retries = 2
    cfg.retry_delay = 0.01
    cfg.retry_max_delay = 0.1
    return cfg


def _manager(storage: Path, cfg: AppConfig) -> TaskManager:
    return TaskManager(
        LegacyDownloadRunner(cfg, SessionManager(cfg), log=lambda *a, **k: None),
        storage,
        max_concurrent=1,
        config=cfg,
    )


def _wait_until(cond, timeout=40):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def _names(directory: Path) -> list:
    return sorted(p.name for p in directory.iterdir() if p.is_file())


def _state_json(directory: Path, base: str, total: int, layout: str,
                part_names: list) -> str:
    return json.dumps(
        {
            "url": "http://example.test/" + base,
            "total_size": total,
            "num_threads": 1,
            "layout": layout,
            "parts": [
                {
                    "index": i,
                    "start": 0,
                    "end": total - 1,
                    "path": str(directory / name),
                    "done": False,
                    "shared": False,
                    "written": 0,
                }
                for i, name in enumerate(part_names)
            ],
        }
    )


class LifecycleTest(unittest.TestCase):
    def test_cancel_remove_then_redownload_is_clean_and_byte_correct(self):
        with TestServer(RangeHandler) as srv:
            cfg = _cfg()
            downloads = Path(tempfile.mkdtemp())
            manager = _manager(Path(tempfile.mkdtemp()), cfg)
            # The per-task cap makes the first attempt partial quickly without
            # slowing the clean re-download.
            first = manager.add(
                DownloadRequest(
                    url=srv.url,
                    directory=str(downloads),
                    speed_limit_bps=384 * 1024,
                ),
                autostart=True,
            )
            self.assertTrue(_wait_until(lambda: manager.get(first).completed > 0))
            manager.cancel_task(first)
            self.assertTrue(
                _wait_until(lambda: manager.get(first).state.value == "Cancelled")
            )
            # Cancel keeps the partial + sidecar for a legitimate resume.
            self.assertTrue(
                _wait_until(lambda: (downloads / "file.bin.dlstate").exists())
            )
            self.assertTrue((downloads / "file.bin").exists())

            manager.remove_task(first)
            self.assertIsNone(manager.get(first))
            self.assertEqual(
                _names(downloads), [], "remove left the task's partial file behind"
            )

            second = manager.add(
                DownloadRequest(url=srv.url, directory=str(downloads)),
                autostart=True,
            )
            self.assertTrue(
                _wait_until(
                    lambda: manager.get(second).state.value
                    in ("Complete", "Failed", "Cancelled")
                )
            )
            self.assertEqual(manager.get(second).state.value, "Complete",
                             manager.get(second).error)
            self.assertEqual(_names(downloads), ["file.bin"],
                             "a duplicate (1) temp/final name was created")
            final = downloads / "file.bin"
            self.assertEqual(final.stat().st_size, len(DATA))
            self.assertEqual(hashlib.sha256(final.read_bytes()).hexdigest(), SOURCE_SHA)
            manager.close()

    def test_clear_failed_removes_that_tasks_files_and_keeps_others(self):
        import tests.helpers as H

        class Get500(H.RangeHandler):
            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(DATA)))
                self.end_headers()

            def do_GET(self):
                self.send_response(500)
                self.end_headers()

        with TestServer(Get500) as srv:
            cfg = _cfg()
            downloads = Path(tempfile.mkdtemp())
            unrelated = downloads / "keep.me"
            unrelated.write_bytes(b"unrelated")
            manager = _manager(Path(tempfile.mkdtemp()), cfg)
            tid = manager.add(
                DownloadRequest(url=srv.url, directory=str(downloads)),
                autostart=True,
            )
            self.assertTrue(
                _wait_until(lambda: manager.get(tid).state.value == "Failed")
            )
            self.assertIn("file.bin", _names(downloads))
            self.assertEqual(manager.clear_failed(), 1)
            self.assertIsNone(manager.get(tid))
            self.assertEqual(_names(downloads), ["keep.me"])
            self.assertEqual(unrelated.read_bytes(), b"unrelated")
            manager.close()

    def test_restart_preserves_resumable_files_then_remove_cleans_them(self):
        with TestServer(RangeHandler) as srv:
            cfg = _cfg()
            downloads = Path(tempfile.mkdtemp())
            storage = Path(tempfile.mkdtemp())
            manager = _manager(storage, cfg)
            tid = manager.add(
                DownloadRequest(
                    url=srv.url,
                    directory=str(downloads),
                    speed_limit_bps=384 * 1024,
                ),
                autostart=True,
            )
            self.assertTrue(_wait_until(lambda: manager.get(tid).completed > 0))
            manager.cancel_task(tid)
            self.assertTrue(
                _wait_until(lambda: manager.get(tid).state.value == "Cancelled")
            )
            manager.shutdown(cancel=True, wait=True, timeout=15)
            resolved = downloads / "file.bin"
            self.assertEqual(manager.store.load_task(tid)["resolved_path"], str(resolved))
            manager.close()

            # A restart must not sweep a task-owned, still-resumable family.
            manager2 = _manager(storage, cfg)
            self.assertIsNotNone(manager2.get(tid))
            self.assertTrue((downloads / "file.bin").exists())
            self.assertTrue((downloads / "file.bin.dlstate").exists())
            self.assertEqual(
                manager2.store.load_task(tid)["resolved_path"], str(resolved)
            )
            manager2.remove_task(tid)
            self.assertEqual(_names(downloads), [])
            manager2.close()

    def test_clear_completed_preserves_the_file(self):
        with TestServer(RangeHandler) as srv:
            cfg = _cfg()
            downloads = Path(tempfile.mkdtemp())
            manager = _manager(Path(tempfile.mkdtemp()), cfg)
            tid = manager.add(
                DownloadRequest(url=srv.url, directory=str(downloads)),
                autostart=True,
            )
            self.assertTrue(
                _wait_until(lambda: manager.get(tid).state.value == "Complete")
            )
            self.assertEqual(manager.clear_completed(), 1)
            self.assertIsNone(manager.get(tid))
            self.assertEqual(_names(downloads), ["file.bin"])
            manager.close()


class CleanupPlanTest(unittest.TestCase):
    def test_direct_partial_is_deleted_before_its_state_marker(self):
        from core import artifacts

        downloads = Path(tempfile.mkdtemp())
        base = downloads / "file.bin"
        base.write_bytes(b"x" * 10)
        (downloads / "file.bin.dlstate").write_text(
            _state_json(downloads, "file.bin", 100, "direct", ["file.bin"])
        )
        plan = artifacts.incomplete_cleanup_plan(base)
        self.assertEqual(plan[0], base)
        self.assertEqual(plan[-1], downloads / "file.bin.dlstate")

    def test_parts_state_never_puts_the_merged_file_on_the_cleanup_plan(self):
        from core import artifacts

        downloads = Path(tempfile.mkdtemp())
        base = downloads / "file.bin"
        base.write_bytes(b"finished")
        (downloads / "file.bin.part1").write_bytes(b"x" * 10)
        (downloads / "file.bin.dlstate").write_text(
            _state_json(downloads, "file.bin", 100, "parts", ["file.bin.part1"])
        )
        plan = artifacts.incomplete_cleanup_plan(base)
        self.assertNotIn(base, plan)
        self.assertIn(downloads / "file.bin.part1", plan)
        self.assertEqual(plan[-1], downloads / "file.bin.dlstate")


class StartupSweepTest(unittest.TestCase):
    def test_only_state_led_orphans_are_removed(self):
        downloads = Path(tempfile.mkdtemp())
        storage = Path(tempfile.mkdtemp())

        # A completed task the database still knows about: its file is owned.
        owned = downloads / "keep.bin"
        owned.write_bytes(b"hello")
        store = TaskStore(storage / "downloads.db")
        store.save_task(
            {
                "id": "owned",
                "url": "http://example.test/keep.bin",
                "filename": "keep.bin",
                "directory": str(downloads),
                "status": "Complete",
                "created_at": time.time(),
                "total_size": 5,
                "resolved_path": str(owned),
            }
        )
        store.close()

        # An abandoned direct partial: state proves it is N13's.
        orphan = downloads / "orphan.bin"
        orphan.write_bytes(b"x" * 10)
        (downloads / "orphan.bin.dlstate").write_text(
            _state_json(downloads, "orphan.bin", 100, "direct", ["orphan.bin"])
        )

        # An unowned full-size file could be a finished download: leave it.
        full = downloads / "full.bin"
        full.write_bytes(b"y" * 100)
        (downloads / "full.bin.dlstate").write_text(
            _state_json(downloads, "full.bin", 100, "direct", ["full.bin"])
        )

        # Parts layout: sidecars are ours; the base is merge output, never a
        # partial, so it must survive.
        parts_base = downloads / "parts.bin"
        parts_base.write_bytes(b"z" * 100)
        (downloads / "parts.bin.part1").write_bytes(b"q" * 10)
        (downloads / "parts.bin.dlstate").write_text(
            _state_json(downloads, "parts.bin", 100, "parts", ["parts.bin.part1"])
        )

        # Not N13's: malformed state and an unrelated temp file.
        (downloads / "fake.dlstate").write_text("not json")
        (downloads / "foreign.tmp").write_bytes(b"t")

        manager = _manager(storage, _cfg())
        try:
            self.assertEqual(
                _names(downloads),
                ["fake.dlstate", "foreign.tmp", "full.bin", "full.bin.dlstate",
                 "keep.bin", "parts.bin"],
            )
        finally:
            manager.close()


if __name__ == "__main__":
    unittest.main()
