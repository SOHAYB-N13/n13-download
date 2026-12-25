"""Audit regression tests for security, concurrency and compatibility fixes."""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from config.settings import AppConfig
from core.multi_internet import (
    BoostRouter,
    NetworkPath,
    _PathRuntime,
    _metered_fields,
    _windows_metered_map,
    clear_discovery_cache,
    proxy_configured,
)
from core.session import SessionManager
from core.task import DownloadTask, TaskStatus
from ui.common import DownloadRequest, TaskManager


class _HeaderEchoServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        self.records: list[dict] = []
        self.redirect_to = ""
        super().__init__(("127.0.0.1", 0), _HeaderEchoHandler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _HeaderEchoHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        srv = self.server
        headers = {k.lower(): v for k, v in self.headers.items()}
        srv.records.append({"path": self.path, "headers": headers})
        if srv.redirect_to and self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", srv.redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps(headers).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class RedirectCookieSecurityTest(unittest.TestCase):
    def _start(self):
        srv = _HeaderEchoServer()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def test_same_origin_redirect_preserves_raw_cookie_and_auth(self):
        srv = self._start()
        srv.redirect_to = srv.url + "/target"
        cfg = AppConfig()
        cfg.block_private_urls = False
        cfg.cookies = "sid=secret-cookie; theme=dark"
        cfg.http_bearer_token = "secret-token"
        sm = SessionManager(cfg)
        try:
            resp = sm.probe_session.get(srv.url + "/redirect", timeout=5)
            self.assertEqual(resp.status_code, 200)
            target_headers = srv.records[-1]["headers"]
            self.assertIn("sid=secret-cookie", target_headers.get("cookie", ""))
            self.assertEqual(target_headers.get("authorization"), "Bearer secret-token")
        finally:
            sm.close()

    def test_cross_origin_redirect_never_leaks_raw_cookie_or_auth(self):
        origin = self._start()
        target = self._start()
        origin.redirect_to = target.url + "/target"
        cfg = AppConfig()
        cfg.block_private_urls = False
        cfg.cookies = "sid=secret-cookie; theme=dark"
        cfg.http_bearer_token = "secret-token"
        sm = SessionManager(cfg)
        try:
            resp = sm.probe_session.get(origin.url + "/redirect", timeout=5)
            self.assertEqual(resp.status_code, 200)
        finally:
            sm.close()
        # First hop (origin) legitimately received the configured headers.
        first_headers = origin.records[0]["headers"]
        self.assertIn("sid=secret-cookie", first_headers.get("cookie", ""))
        self.assertEqual(first_headers.get("authorization"), "Bearer secret-token")
        # The unrelated redirect host must not receive either secret.
        target_headers = target.records[-1]["headers"]
        self.assertNotIn("sid=secret-cookie", target_headers.get("cookie", ""))
        self.assertNotIn("authorization", target_headers)

    def test_cross_origin_path_session_never_leaks_raw_cookie(self):
        origin = self._start()
        target = self._start()
        origin.redirect_to = target.url + "/target"
        cfg = AppConfig()
        cfg.block_private_urls = False
        cfg.cookies = "sid=secret-cookie"
        sm = SessionManager(cfg)
        try:
            path = NetworkPath(
                id="lo", name="Loopback", ipv4="127.0.0.1",
                gateway="127.0.0.1", synthetic=True,
            )
            bound = sm.get_path_session(path, socket.AF_INET)
            self.assertIsNotNone(bound)
            resp = bound.get(origin.url + "/redirect", timeout=5)
            self.assertEqual(resp.status_code, 200)
        finally:
            sm.close()
        self.assertNotIn(
            "secret-cookie", target.records[-1]["headers"].get("cookie", "")
        )


class BoostRouterConcurrencyTest(unittest.TestCase):
    def test_status_and_log_callbacks_run_outside_router_lock(self):
        paths = [
            NetworkPath(
                id="p1", name="Ethernet", ipv4="127.0.0.2",
                gateway="10.0.0.1", synthetic=True,
            ),
            NetworkPath(
                id="p2", name="Ethernet 2", ipv4="127.0.0.3",
                gateway="10.0.0.2", synthetic=True,
            ),
        ]
        rt = [
            _PathRuntime(p, socket.AF_INET, "", object(), p.ipv4) for p in paths
        ]
        deadlocks: list[str] = []
        callbacks: list[str] = []
        holder: dict = {}

        def probe_other_thread(label: str) -> None:
            router = holder.get("router")
            if router is None:
                return
            callbacks.append(label)
            done = threading.Event()
            result: dict = {}

            def run():
                try:
                    result["snapshot"] = router.snapshot()["state"]
                    route = router.choose_route()
                    result["route"] = route.path_id if route is not None else None
                except Exception as exc:  # pragma: no cover
                    result["error"] = repr(exc)
                finally:
                    done.set()

            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            if not done.wait(1.5):
                deadlocks.append(label)

        def on_status(_snap):
            probe_other_thread("status")

        def log(_message):
            probe_other_thread("log")

        router = BoostRouter(
            rt, on_status=on_status, log=log, status_interval=0.01
        )
        holder["router"] = router
        router.mark_failure("p2", "network")  # continuing_on_one callback
        router.mark_failure("p1", "network")  # fallback callback + log
        self.assertEqual(deadlocks, [], f"callbacks blocked while holding lock: {deadlocks}")
        self.assertIn("status", callbacks)
        self.assertIn("log", callbacks)
        self.assertTrue(router.fallback_latched)
        router.stop()


class MeteredAndProxyAuditTest(unittest.TestCase):
    def setUp(self):
        clear_discovery_cache()

    def tearDown(self):
        clear_discovery_cache()

    def test_metered_cache_invalidates_on_adapter_signature_change(self):
        calls = {"n": 0}

        def probe():
            calls["n"] += 1
            return (
                {
                    "a": {"cost": "Unrestricted", "connectivity": "InternetAccess"},
                },
                True,
            )

        sig1 = (("a", 1, 1),)
        sig2 = (("a", 2, 1),)
        with patch("core.multi_internet._run_windows_metered_probe", side_effect=probe):
            m1, ok1 = _windows_metered_map(adapter_signature=sig1)
            m2, ok2 = _windows_metered_map(adapter_signature=sig1)
            m3, ok3 = _windows_metered_map(adapter_signature=sig2)
        self.assertTrue(ok1 and ok2 and ok3)
        self.assertEqual(m1, m2)
        self.assertEqual(calls["n"], 2)
        self.assertIn("a", m3)

    def test_metered_probe_is_single_flight_and_empty_cost_is_unknown(self):
        calls = {"n": 0}
        lock = threading.Lock()

        def slow_probe():
            with lock:
                calls["n"] += 1
            time.sleep(0.08)
            return (
                {"a": {"cost": "Unrestricted", "connectivity": "InternetAccess"}},
                True,
            )

        sig = (("a", 1, 1),)
        results = []
        with patch("core.multi_internet._run_windows_metered_probe", side_effect=slow_probe):
            threads = [
                threading.Thread(
                    target=lambda: results.append(
                        _windows_metered_map(adapter_signature=sig)
                    )
                )
                for _ in range(4)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
        self.assertEqual(len(results), 4)
        self.assertEqual(calls["n"], 1, "concurrent cold callers spawned duplicate probes")
        self.assertEqual(_metered_fields({"cost": ""}, True), (True, False))

    def test_any_proxy_scheme_disables_boost(self):
        cfg = AppConfig()
        with patch(
            "urllib.request.getproxies",
            return_value={"socks5": "socks5://127.0.0.1:1080"},
        ):
            self.assertTrue(proxy_configured(cfg))
        with patch(
            "urllib.request.getproxies",
            return_value={"ftp": "http://127.0.0.1:8080"},
        ):
            self.assertTrue(proxy_configured(cfg))
        with patch("urllib.request.getproxies", return_value={"no": "localhost"}):
            self.assertFalse(proxy_configured(cfg))


class LegacyTaskBoostCompatibilityTest(unittest.TestCase):
    def test_legacy_empty_boost_mode_restores_as_normal(self):
        task = DownloadTask(url="https://x.test/a.bin", directory="C:/dl")
        self.assertEqual(task.boost_mode, "")
        request = TaskManager._request_for(task)
        self.assertEqual(request.boost_mode, "normal")
        explicit = DownloadTask(
            url="https://x.test/b.bin", directory="C:/dl", boost_mode="boost"
        )
        self.assertEqual(TaskManager._request_for(explicit).boost_mode, "boost")

    def test_retry_clears_previous_runtime_boost_status(self):
        class DummyRunner:
            last_error = ""

            def analyze(self, task_id, request, control):
                return None

            def download(self, task_id, request, analysis, progress, control,
                         status_callback=None, path_callback=None, smart_callback=None):
                return True

        with tempfile.TemporaryDirectory(prefix="n13-boost-audit-") as tmp:
            manager = TaskManager(DummyRunner(), Path(tmp), max_concurrent=1)
            tid = manager.add(
                DownloadRequest(
                    url="https://x.test/retry.bin",
                    directory=str(Path(tmp) / "dl"),
                    boost_mode="boost",
                ),
                autostart=False,
            )
            rec = manager._tasks[tid]
            rec.task.force_status(TaskStatus.FAILED)
            rec.boost_status = {
                "active": True, "state": "active", "combined_speed_bps": 1,
                "connections": [], "failed": [],
            }
            self.assertIn("boost_status", manager.get(tid).to_dict())
            manager.retry_task(tid)
            rec = manager._tasks[tid]
            self.assertEqual(rec.boost_status, {})
            self.assertNotIn("boost_status", manager.get(tid).to_dict())
            manager.close() if hasattr(manager, "close") else None


if __name__ == "__main__":
    unittest.main()
