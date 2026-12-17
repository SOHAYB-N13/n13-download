"""End-to-end category routing using isolated temporary destinations."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import core.paths
from config.settings import AppConfig
from core.session import SessionManager
from core.store import TaskStore

SMALL = (b"N13 category payload test 0123456789\n" * 2048)  # ~70 KB
EDGE = hashlib.sha256(SMALL).hexdigest()
SLOW = (b"slow transfer payload 0123456789\n" * 20000)  # ~640 KB


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _route(self):
        return self.path.split("?", 1)[0]

    def _headers(self, status: int, length: int, content_type: str, start: int = 0):
        total = length if start == 0 and status == 200 else self._total
        self.send_response(status)
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{start + length - 1}/{self._total}")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.end_headers()

    def do_HEAD(self):
        path = self._route()
        if path == "/missing":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/slow.jpg":
            self._total = len(SLOW)
            self._headers(200, len(SLOW), "image/jpeg")
            return
        self._total = len(SMALL)
        ctype = {
            "/photo.jpg": "image/jpeg",
            "/movie.mp4": "video/mp4",
            "/song.flac": "audio/flac",
            "/doc.pdf": "application/pdf",
            "/archive.zip": "application/zip",
            "/installer.exe": "application/octet-stream",
            "/mystery": "image/png",
        }.get(path, "application/octet-stream")
        self._headers(200, len(SMALL), ctype)

    def do_GET(self):
        path = self._route()
        if path == "/missing":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/slow.jpg":
            payload = SLOW
            ctype = "image/jpeg"
        else:
            payload = SMALL
            ctype = {
                "/photo.jpg": "image/jpeg",
                "/movie.mp4": "video/mp4",
                "/song.flac": "audio/flac",
                "/doc.pdf": "application/pdf",
                "/archive.zip": "application/zip",
                "/installer.exe": "application/octet-stream",
                "/mystery": "image/png",
            }.get(path, "application/octet-stream")
        self._total = len(payload)
        rng = self.headers.get("Range")
        start, end = 0, len(payload) - 1
        status = 200
        if rng:
            try:
                spec = rng.split("=", 1)[1]
                a, b = (spec.split("-", 1) + [""])[:2]
                start = int(a) if a else 0
                end = int(b) if b else len(payload) - 1
                end = min(end, len(payload) - 1)
                status = 206
            except (ValueError, IndexError):
                start, end, status = 0, len(payload) - 1, 200
        body = payload[start : end + 1]
        self._headers(status, len(body), ctype, start)
        try:
            if path == "/slow.jpg":
                for i in range(0, len(body), 8192):
                    self.wfile.write(body[i : i + 8192])
                    self.wfile.flush()
                    time.sleep(0.03)
            else:
                self.wfile.write(body)
        except OSError:
            pass


class _Server:
    def __enter__(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()
        return False

    def url(self, path: str) -> str:
        return self.base + path


class SmartCategoryIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="n13-smart-cat-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.patches = [
            # Modules import config_dir/data_dir directly.  Patch the Windows
            # environment that those functions read, so Api.shutdown() and the
            # task store can never save this test's settings into the real
            # %LOCALAPPDATA%\N13 profile.
            patch.dict(os.environ, {
                "LOCALAPPDATA": str(self.tmp / "AppData" / "Local"),
            }),
            patch.object(core.paths, "data_dir", return_value=self.tmp / "data"),
            patch.object(core.paths, "config_dir", return_value=self.tmp / "config"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

        from ui.api import Api

        self.downloads_dir = self.tmp / "Custom Downloads"
        self.cfg = AppConfig()
        self.cfg.download_dir = str(self.downloads_dir)
        self.cfg.auto_start_server = False
        self.cfg.block_private_urls = False
        self.cfg.connection_mode = "manual"
        self.cfg.num_threads = 2
        self.cfg.max_concurrent = 2
        self.cfg.max_retries = 1
        self.cfg.retry_delay = 0.01
        self.cfg.retry_max_delay = 0.05
        self.cfg.duplicate_policy = "rename"
        self.api = Api(self.cfg, SessionManager(self.cfg))
        self.addCleanup(self.api.shutdown)

    def _wait(self, task_id: str, states: set[str], timeout: float = 30.0) -> dict:
        deadline = time.monotonic() + timeout
        last = {}
        while time.monotonic() < deadline:
            snap = self.api.get_download(task_id) or {}
            last = snap
            if snap.get("state") in states:
                return snap
            time.sleep(0.02)
        self.fail(f"task {task_id} did not reach {sorted(states)}; last={last}")

    def test_each_category_creates_its_subfolder_in_custom_destination(self):
        routes = [
            ("/photo.jpg", "Images", "photo.jpg"),
            ("/movie.mp4", "Videos", "movie.mp4"),
            ("/song.flac", "Audio", "song.flac"),
            ("/doc.pdf", "Documents", "doc.pdf"),
            ("/archive.zip", "Archives", "archive.zip"),
            ("/installer.exe", "Other", "installer.exe"),
        ]
        with _Server() as srv:
            for path, cat, filename in routes:
                tid = self.api.add_download(srv.url(path), autostart=True)
                snap = self._wait(tid, {"Complete", "Failed", "Cancelled"})
                self.assertEqual(snap.get("state"), "Complete", f"{path}: {snap}")
                self.assertEqual(snap.get("category"), cat, path)
                expected_dir = os.path.normcase(str(self.downloads_dir / cat))
                self.assertEqual(os.path.normcase(snap.get("directory", "")), expected_dir, path)
                target = self.downloads_dir / cat / filename
                self.assertTrue(target.is_file(), f"missing {target}")
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), EDGE, path)

    def test_mime_type_is_used_when_url_has_no_extension(self):
        with _Server() as srv:
            url = srv.url("/mystery")
            probe = self.api.probe_url(url)
            self.assertTrue(probe.get("ok"), probe)
            self.assertEqual(probe.get("content_type"), "image/png")
            self.assertEqual(probe.get("category"), "Images")
            tid = self.api.add_download(url, autostart=True, content_type=probe["content_type"])
            snap = self._wait(tid, {"Complete", "Failed", "Cancelled"})
            self.assertEqual(snap.get("state"), "Complete", snap)
            self.assertEqual(snap.get("category"), "Images")
            self.assertEqual(
                os.path.normcase(snap.get("directory", "")),
                os.path.normcase(str(self.downloads_dir / "Images")),
            )
            # The engine appends the Content-Type extension to an extensionless
            # URL segment, so the saved file is mystery.png.
            target = self.downloads_dir / "Images" / "mystery.png"
            self.assertTrue(target.is_file())
            self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), EDGE)

    def test_duplicate_filename_is_renamed_inside_category_folder(self):
        with _Server() as srv:
            url = srv.url("/photo.jpg")
            first = self.api.add_download(
                url, label="photo.jpg", autostart=True,
                allow_duplicate=True, resolve_conflict="rename",
            )
            s1 = self._wait(first, {"Complete", "Failed", "Cancelled"})
            self.assertEqual(s1.get("state"), "Complete", s1)
            second = self.api.add_download(
                url, label="photo.jpg", autostart=True,
                allow_duplicate=True, resolve_conflict="rename",
            )
            s2 = self._wait(second, {"Complete", "Failed", "Cancelled"})
            self.assertEqual(s2.get("state"), "Complete", s2)
            folder = self.downloads_dir / "Images"
            names = sorted(p.name for p in folder.iterdir() if p.is_file() and p.suffix == ".jpg")
            self.assertEqual(names, ["photo (1).jpg", "photo.jpg"])
            for name in names:
                self.assertEqual(hashlib.sha256((folder / name).read_bytes()).hexdigest(), EDGE)

    def test_project_directory_also_gets_category_subfolders(self):
        project_dir = self.tmp / "Project Folder"
        created = self.api.create_project(name="Category Project", directory=str(project_dir))
        self.assertTrue(created.get("ok"), created)
        pid = created["project"]["id"]
        with _Server() as srv:
            tid = self.api.add_download(srv.url("/movie.mp4"), project_id=pid, autostart=True)
            snap = self._wait(tid, {"Complete", "Failed", "Cancelled"})
            self.assertEqual(snap.get("state"), "Complete", snap)
            self.assertEqual(snap.get("project_id"), pid)
            self.assertEqual(
                os.path.normcase(snap.get("directory", "")),
                os.path.normcase(str(project_dir / "Videos")),
            )
            self.assertTrue((project_dir / "Videos" / "movie.mp4").is_file())

            report = self.api.add_batch_report(
                [srv.url("/song.flac")], "", project_id=pid, autostart=True,
            )
            self.assertEqual(report["added"], 1, report)
            snap2 = self._wait(report["ids"][0], {"Complete", "Failed", "Cancelled"})
            self.assertEqual(snap2.get("state"), "Complete", snap2)
            self.assertEqual(
                os.path.normcase(snap2.get("directory", "")),
                os.path.normcase(str(project_dir / "Audio")),
            )
            self.assertTrue((project_dir / "Audio" / "song.flac").is_file())

    def test_pause_resume_keeps_category_destination(self):
        with _Server() as srv:
            tid = self.api.add_download(srv.url("/slow.jpg"), autostart=True)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                snap = self.api.get_download(tid) or {}
                if snap.get("state") == "Downloading" and (snap.get("completed") or 0) > 0:
                    break
                if snap.get("state") in {"Complete", "Failed", "Cancelled"}:
                    self.fail(f"slow download ended before pause: {snap}")
                time.sleep(0.02)
            self.api.pause_download(tid)
            paused = self._wait(tid, {"Paused", "Complete", "Failed", "Cancelled"}, timeout=10)
            if paused.get("state") == "Complete":
                self.skipTest("slow download completed before pause could take effect")
            self.assertEqual(paused.get("state"), "Paused", paused)
            self.api.resume_download(tid)
            done = self._wait(tid, {"Complete", "Failed", "Cancelled"}, timeout=30)
            self.assertEqual(done.get("state"), "Complete", done)
            self.assertEqual(done.get("category"), "Images")
            target = self.downloads_dir / "Images" / "slow.jpg"
            self.assertTrue(target.is_file())
            self.assertEqual(target.stat().st_size, len(SLOW))

    def test_legacy_db_rows_keep_category_and_directory(self):
        store = TaskStore(self.tmp / "legacy.db")
        try:
            old_dir = str(self.tmp / "Old Downloads" / "Music")
            store.save_task({
                "id": "legacy1", "url": "https://old.example/song.mp3",
                "filename": "song.mp3", "directory": old_dir,
                "label": "song.mp3", "total_size": 10, "downloaded_size": 10,
                "status": "Complete", "created_at": 1.0, "completed_at": 2.0,
                "category": "Music", "content_type": "audio/mpeg",
            })
            store.add_history({
                "task_id": "legacy1", "name": "song.mp3",
                "url": "https://old.example/song.mp3", "directory": old_dir,
                "category": "Music", "size_bytes": 10, "status": "Complete",
                "duration": 1.0, "avg_speed": 10.0, "finished": "2025-01-01 00:00:00",
            })
            row = store.load_task("legacy1")
            hist = store.list_history(10)
            self.assertIsNotNone(row)
            self.assertEqual(row["category"], "Music")
            self.assertEqual(row["directory"], old_dir)
            self.assertEqual(hist[0]["category"], "Music")
            self.assertEqual(hist[0]["directory"], old_dir)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
