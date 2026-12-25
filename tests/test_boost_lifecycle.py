"""Application-lifecycle and Boost integration tests.

These drive the real ``Api``/``TaskManager``/``LegacyDownloadRunner`` stack
against controlled loopback servers in an isolated ``LOCALAPPDATA`` profile
(``tests/conftest.py``).  They cover startup, persistence, shutdown/restart,
pause/resume, cancel/retry, multiple simultaneous downloads, Boost shutdown
and network-loss recovery without touching real user data or mobile data.
"""

from __future__ import annotations

import hashlib
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from config.loader import load_config, save_config
from config.settings import AppConfig
from core.paths import data_dir
from core.session import SessionManager
from core.store import TaskStore
from tests.helpers import DATA, RangeHandler, TestServer
from tests.test_multi_internet_boost import (
    DATA as BOOST_DATA,
    boost_env,
    boost_server,
)
from ui.api import Api
from ui.common import DownloadRequest

SOURCE_SHA = hashlib.sha256(DATA).hexdigest()
BOOST_SHA = hashlib.sha256(BOOST_DATA).hexdigest()


def _cfg(**overrides) -> AppConfig:
    cfg = AppConfig()
    cfg.block_private_urls = False
    cfg.auto_start_server = False
    cfg.scheduler_enabled = False
    cfg.connection_mode = "manual"
    cfg.num_threads = 2
    cfg.min_part_size = 128 * 1024
    cfg.verify_size = True
    cfg.max_retries = 4
    cfg.retry_delay = 0.01
    cfg.retry_backoff = 1.0
    cfg.retry_max_delay = 0.05
    cfg.probe_connect_timeout = 2.0
    cfg.probe_read_timeout = 2.0
    cfg.probe_head_timeout = 0.5
    cfg.startup_connect_timeout = 2.0
    cfg.startup_read_timeout = 2.0
    cfg.startup_max_attempts = 3
    cfg.stall_timeout = 5.0
    cfg.pool_connections = 8
    cfg.pool_maxsize = 8
    cfg.max_concurrent = 2
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _api(cfg: AppConfig):
    sm = SessionManager(cfg)
    api = Api(cfg, sm)
    return api, sm


def _wait_until(cond, timeout: float = 20.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return False


def _wait_state(api: Api, task_id: str, states, timeout: float = 20.0):
    wanted = set(states)
    ok = _wait_until(
        lambda: (snap := api._manager.get(task_id)) is not None
        and snap.state.value in wanted,
        timeout=timeout,
    )
    snap = api._manager.get(task_id)
    if not ok:
        raise AssertionError(
            f"task {task_id} did not reach {sorted(wanted)}; "
            f"state={getattr(snap, 'state', None)} error={getattr(snap, 'error', '')}"
        )
    return snap


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.is_file())


def _load_row(task_id: str):
    store = TaskStore(data_dir() / "downloads.db")
    try:
        return store.load_task(task_id)
    finally:
        store.close()


class LifecycleBase(unittest.TestCase):
    def setUp(self) -> None:
        # Other tests in the same pytest process may intentionally leave
        # daemon workers alive; only assert on threads created by this test.
        self._threads_before = {id(t) for t in threading.enumerate()}

    def _assert_workers_stopped(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            alive = [
                t.name
                for t in threading.enumerate()
                if id(t) not in self._threads_before
                and t.is_alive()
                and t.name.startswith(("n13-task-", "n13-dl", "n13-checkpoint"))
            ]
            if not alive:
                return
            time.sleep(0.05)
        self.fail(f"worker threads still alive: {alive}")

    def _assert_session_closed(self, api: Api) -> None:
        self.assertEqual(api._session._path_sessions, {})
        self.assertIsNone(api._session._session)
        self.assertIsNone(api._session._probe_session)

    def _cleanup(self, api: Api) -> None:
        api._cleanup()
        self._assert_workers_stopped()
        self._assert_session_closed(api)


class ApiLifecycleTest(LifecycleBase):
    def test_fresh_startup_normal_download_completion_and_cleanup(self):
        with TemporaryDirectory(prefix="n13-life-dl-") as tmp:
            downloads = Path(tmp) / "downloads"
            downloads.mkdir()
            with TestServer(RangeHandler) as srv:
                api, _sm = _api(_cfg())
                events = []
                api._manager.subscribe(
                    lambda ev, snap: events.append((ev, snap.id, snap.state.value))
                )
                tid = api.add_download(
                    srv.url, str(downloads), boost_mode="normal"
                )
                snap = _wait_state(api, tid, {"Complete"})
                self.assertEqual(snap.error, "")
                final = downloads / "file.bin"
                self.assertTrue(final.exists())
                self.assertEqual(final.stat().st_size, len(DATA))
                self.assertEqual(_sha(final), SOURCE_SHA)
                self.assertEqual(_files(downloads), ["file.bin"])
                self.assertEqual(snap.boost_status, {})
                finished = [
                    e for e in events
                    if e[0] == "finished" and e[1] == tid
                ]
                self.assertEqual(len(finished), 1)
                row = api._manager.store.load_task(tid)
                self.assertEqual(row["status"], "Complete")
                self._cleanup(api)

    def test_existing_settings_and_database_are_loaded(self):
        with TemporaryDirectory(prefix="n13-life-profile-") as tmp:
            cfg = _cfg(
                boost_auto=True,
                boost_allow_metered=True,
                max_concurrent=4,
            )
            save_config(cfg)
            loaded = load_config()
            self.assertTrue(loaded.boost_auto)
            self.assertTrue(loaded.boost_allow_metered)
            self.assertEqual(loaded.max_concurrent, 4)

            store = TaskStore(data_dir() / "downloads.db")
            store.save_task(
                {
                    "id": "existing-task",
                    "url": "http://example.test/existing.bin",
                    "filename": "existing.bin",
                    "directory": str(Path(tmp) / "dl"),
                    "status": "Queued",
                    "created_at": time.time(),
                    "boost_mode": "normal",
                }
            )
            store.close()

            api, _sm = _api(loaded)
            snap = api._manager.get("existing-task")
            self.assertIsNotNone(snap)
            self.assertEqual(snap.request.boost_mode, "normal")
            # resume_on_startup is off: a restored queued task must stay queued
            # even though the scheduler initialises its gate as open.
            self.assertEqual(snap.state.value, "Queued")
            self._cleanup(api)

    def test_shutdown_during_normal_download_restart_and_resume(self):
        with TemporaryDirectory(prefix="n13-life-shutdown-") as tmp:
            downloads = Path(tmp) / "downloads"
            downloads.mkdir()
            with TestServer(RangeHandler) as srv:
                api, _sm = _api(_cfg(max_concurrent=1))
                tid = api._manager.add(
                    DownloadRequest(
                        url=srv.url,
                        directory=str(downloads),
                        boost_mode="normal",
                        # Slow enough to catch mid-transfer, fast enough to
                        # finish after restart without a long test.
                        speed_limit_bps=2 * 1024 * 1024,
                    )
                )
                self.assertTrue(
                    _wait_until(
                        lambda: (s := api._manager.get(tid)) is not None
                        and s.completed > 0
                    )
                )
                api._cleanup()
                self._assert_workers_stopped()
                self._assert_session_closed(api)
                row = _load_row(tid)
                self.assertIn(row["status"], ("Downloading", "Paused"))
                self.assertTrue((downloads / "file.bin").exists())
                self.assertTrue((downloads / "file.bin.dlstate").exists())

                api2, _sm2 = _api(
                    _cfg(max_concurrent=1, resume_on_startup=True)
                )
                snap = _wait_state(api2, tid, {"Complete"})
                self.assertEqual(snap.error, "")
                final = downloads / "file.bin"
                self.assertEqual(_sha(final), SOURCE_SHA)
                self.assertEqual(_files(downloads), ["file.bin"])
                self._cleanup(api2)

    def test_restart_paused_download_stays_paused_until_resumed(self):
        with TemporaryDirectory(prefix="n13-life-paused-") as tmp:
            downloads = Path(tmp) / "downloads"
            downloads.mkdir()
            with TestServer(RangeHandler) as srv:
                api, _sm = _api(_cfg(max_concurrent=1))
                tid = api._manager.add(
                    DownloadRequest(
                        url=srv.url,
                        directory=str(downloads),
                        boost_mode="normal",
                        speed_limit_bps=2 * 1024 * 1024,
                    )
                )
                self.assertTrue(
                    _wait_until(
                        lambda: (s := api._manager.get(tid)) is not None
                        and s.completed > 0
                    )
                )
                api.pause_download(tid)
                paused = _wait_state(api, tid, {"Paused"})
                before = paused.completed
                time.sleep(0.2)
                self.assertEqual(api._manager.get(tid).completed, before)
                api._cleanup()
                self._assert_workers_stopped()

                api2, _sm2 = _api(
                    _cfg(max_concurrent=1, resume_on_startup=True)
                )
                time.sleep(0.3)
                self.assertEqual(api2._manager.get(tid).state.value, "Paused")
                api2.resume_download(tid)
                snap = _wait_state(api2, tid, {"Complete"})
                self.assertEqual(snap.error, "")
                self.assertEqual(_sha(downloads / "file.bin"), SOURCE_SHA)
                self.assertEqual(_files(downloads), ["file.bin"])
                self._cleanup(api2)

    def test_pause_resume_cancel_and_retry(self):
        with TemporaryDirectory(prefix="n13-life-control-") as tmp:
            downloads = Path(tmp) / "downloads"
            downloads.mkdir()
            with TestServer(RangeHandler) as srv:
                api, _sm = _api(_cfg(max_concurrent=1))
                tid = api._manager.add(
                    DownloadRequest(
                        url=srv.url,
                        directory=str(downloads),
                        boost_mode="normal",
                        speed_limit_bps=2 * 1024 * 1024,
                    )
                )
                self.assertTrue(
                    _wait_until(
                        lambda: (s := api._manager.get(tid)) is not None
                        and s.completed > 0
                    )
                )
                api.pause_download(tid)
                paused = _wait_state(api, tid, {"Paused"})
                before = paused.completed
                time.sleep(0.2)
                self.assertEqual(api._manager.get(tid).completed, before)
                api.resume_download(tid)
                self.assertTrue(
                    _wait_until(
                        lambda: (s := api._manager.get(tid)) is not None
                        and s.completed > before
                    )
                )
                api.cancel_download(tid)
                _wait_state(api, tid, {"Cancelled"})
                self.assertTrue((downloads / "file.bin.dlstate").exists())
                api.retry_download(tid)
                snap = _wait_state(api, tid, {"Complete"})
                self.assertEqual(snap.error, "")
                self.assertEqual(_sha(downloads / "file.bin"), SOURCE_SHA)
                self.assertEqual(_files(downloads), ["file.bin"])
                self._cleanup(api)

    def test_multiple_simultaneous_normal_downloads(self):
        with TemporaryDirectory(prefix="n13-life-multi-") as tmp:
            dirs = [Path(tmp) / f"dl{i}" for i in range(2)]
            for d in dirs:
                d.mkdir()
            with TestServer(RangeHandler) as srv:
                api, _sm = _api(_cfg(max_concurrent=2))
                events = []
                api._manager.subscribe(
                    lambda ev, snap: events.append((ev, snap.id))
                )
                ids = [
                    api.add_download(srv.url, str(d), boost_mode="normal")
                    for d in dirs
                ]
                for tid in ids:
                    snap = _wait_state(api, tid, {"Complete"})
                    self.assertEqual(snap.error, "")
                for d in dirs:
                    self.assertEqual(_sha(d / "file.bin"), SOURCE_SHA)
                    self.assertEqual(_files(d), ["file.bin"])
                for tid in ids:
                    self.assertEqual(
                        sum(1 for ev, t in events if ev == "finished" and t == tid),
                        1,
                    )
                self._cleanup(api)

    def test_network_loss_and_recovery_retries_to_exact_file(self):
        with TemporaryDirectory(prefix="n13-life-net-") as tmp:
            downloads = Path(tmp) / "downloads"
            downloads.mkdir()
            with TestServer(RangeHandler) as srv:
                RangeHandler.fail_requests = 2
                api, _sm = _api(_cfg(max_concurrent=1))
                tid = api.add_download(
                    srv.url, str(downloads), boost_mode="normal"
                )
                snap = _wait_state(api, tid, {"Complete"})
                self.assertEqual(snap.error, "")
                self.assertEqual(_sha(downloads / "file.bin"), SOURCE_SHA)
                self.assertEqual(_files(downloads), ["file.bin"])
                self._cleanup(api)


class BoostLifecycleTest(LifecycleBase):
    def test_shutdown_during_boost_restart_and_resume(self):
        with TemporaryDirectory(prefix="n13-life-boost-shutdown-") as tmp:
            downloads = Path(tmp) / "downloads"
            downloads.mkdir()
            with boost_env(), boost_server(
                BOOST_DATA,
                throttle_sources={"127.0.0.2": 0.02, "127.0.0.3": 0.02},
            ) as srv:
                api, _sm = _api(_cfg(max_concurrent=1))
                tid = api.add_download(
                    srv.url,
                    str(downloads),
                    boost_mode="boost",
                )
                self.assertTrue(
                    _wait_until(
                        lambda: (s := api._manager.get(tid)) is not None
                        and s.completed > 0
                    )
                )
                self.assertTrue(
                    _wait_until(
                        lambda: (s := api._manager.get(tid)) is not None
                        and bool(s.boost_status)
                    )
                )
                api._cleanup()
                self._assert_workers_stopped()
                self._assert_session_closed(api)
                row = _load_row(tid)
                self.assertIn(row["status"], ("Downloading", "Paused"))
                self.assertEqual(row["boost_mode"], "boost")
                self.assertTrue((downloads / "file.bin").exists())
                self.assertTrue((downloads / "file.bin.dlstate").exists())

                # The same server stays up; make the resumed transfer fast.
                srv.throttle_sources.clear()
                api2, _sm2 = _api(
                    _cfg(max_concurrent=1, resume_on_startup=True)
                )
                snap = _wait_state(api2, tid, {"Complete"})
                self.assertEqual(snap.error, "")
                self.assertEqual(snap.request.boost_mode, "boost")
                self.assertEqual(_sha(downloads / "file.bin"), BOOST_SHA)
                self.assertEqual(_files(downloads), ["file.bin"])
                self.assertEqual(len(api2._session._path_sessions), 2)
                self._cleanup(api2)

    def test_multiple_simultaneous_boost_downloads(self):
        with TemporaryDirectory(prefix="n13-life-boost-multi-") as tmp:
            dirs = [Path(tmp) / f"dl{i}" for i in range(2)]
            for d in dirs:
                d.mkdir()
            with boost_env(), boost_server(BOOST_DATA) as srv:
                api, _sm = _api(_cfg(max_concurrent=2))
                events = []
                api._manager.subscribe(
                    lambda ev, snap: events.append((ev, snap.id))
                )
                ids = [
                    api.add_download(srv.url, str(d), boost_mode="boost")
                    for d in dirs
                ]
                for tid in ids:
                    snap = _wait_state(api, tid, {"Complete"})
                    self.assertEqual(snap.error, "")
                    self.assertTrue(snap.boost_status)
                    self.assertIn(
                        snap.boost_status.get("state"),
                        ("active", "continuing_on_one"),
                    )
                    self.assertEqual(_load_row(tid)["status"], "Complete")
                    self.assertEqual(
                        sum(
                            1 for ev, t in events
                            if ev == "finished" and t == tid
                        ),
                        1,
                    )
                for d in dirs:
                    self.assertEqual(_sha(d / "file.bin"), BOOST_SHA)
                    self.assertEqual(_files(d), ["file.bin"])
                self.assertEqual(len(api._session._path_sessions), 2)
                self._cleanup(api)

    def test_boost_network_loss_and_recovery(self):
        with TemporaryDirectory(prefix="n13-life-boost-net-") as tmp:
            downloads = Path(tmp) / "downloads"
            downloads.mkdir()
            counts = {"127.0.0.2": 0, "127.0.0.3": 0}

            def fail_once(handler):
                src = handler.client_address[0]
                counts[src] = counts.get(src, 0) + 1
                if counts[src] <= 1:
                    handler.send_response(503)
                    handler.send_header("Retry-After", "0")
                    handler.send_header("Content-Length", "0")
                    handler.end_headers()
                    return True
                return False

            with boost_env(), boost_server(
                BOOST_DATA,
                fail_sources={
                    "127.0.0.2": fail_once,
                    "127.0.0.3": fail_once,
                },
            ) as srv:
                api, _sm = _api(_cfg(max_concurrent=1))
                tid = api.add_download(
                    srv.url, str(downloads), boost_mode="boost"
                )
                snap = _wait_state(api, tid, {"Complete"})
                self.assertEqual(snap.error, "")
                self.assertEqual(_sha(downloads / "file.bin"), BOOST_SHA)
                self.assertEqual(_files(downloads), ["file.bin"])
                self._cleanup(api)


if __name__ == "__main__":
    unittest.main()
