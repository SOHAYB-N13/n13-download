"""Turn-10 performance/reliability regression tests.

These tests pin the integrity-preserving performance fixes:
  * one transfer session/pool across retries and verification probes;
  * slow-shed compares against currently active peers, not historical
    aggregate or lifetime rates, preventing global-dip reconnect waves while
    still replacing a genuinely slow outlier;
  * warm verification probes reuse transport connections.
Every completed download verifies exact bytes.
"""
from __future__ import annotations

import hashlib
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.download import DownloadController
from core.part_scheduler import PartCoordinator
from core.parts import build_direct_parts
from core.session import SessionManager
from tests.helpers import DATA, TestServer, test_config as _make_config


SOURCE_SHA = hashlib.sha256(DATA).hexdigest()


def _pre_analysis(total_size: int, supports_range: bool):
    return SimpleNamespace(
        ok=True, total_size=total_size, supports_range=supports_range,
        filename="file.bin", error="", final_url="", probe_seconds=0.01,
    )


class _DummyResponse:
    def close(self) -> None:
        pass


def _make_wave_coordinator(count: int = 4, part_size: int = 8 * 1024 * 1024):
    total = count * part_size
    root = Path(tempfile.mkdtemp(prefix="n13-t10-watchdog-"))
    parts = build_direct_parts(total, count, root / "file.bin", 64)
    coord = PartCoordinator(parts, split_floor=128 * 1024)
    attempts = []
    for part in parts:
        attempt = coord.begin_attempt(part, _DummyResponse())
        attempts.append(attempt)
    return root, coord, parts, attempts


def _seed_low_recent_speed(part, attempt, t0: float, initial: int = 512 * 1024) -> None:
    """Give an attempt a fast lifetime average but a low 2-second speed."""
    part.advance(initial)
    attempt.started_at = t0
    attempt.last_byte_at = t0
    attempt.note_progress(initial, now=t0 + 1.0)
    # Sample at t0+9, then tiny delivery over 1 s => recent speed ~1 KiB/s
    # while lifetime average ~52 KiB/s and historical link rate stays high.
    attempt.note_progress(1, now=t0 + 9.0)
    attempt.note_progress(1024, now=t0 + 10.0)


class WatchdogRecentPeerTest(unittest.TestCase):
    def setUp(self):
        self._roots = []

    def tearDown(self):
        for root in self._roots:
            shutil.rmtree(root, ignore_errors=True)

    def test_global_slowdown_does_not_shed_every_connection(self):
        root, coord, parts, attempts = _make_wave_coordinator()
        self._roots.append(root)
        t0 = 1000.0
        coord.best_link_rate = 8 * 1024 * 1024
        for part, attempt in zip(parts, attempts):
            _seed_low_recent_speed(part, attempt, t0)
        counts = coord.monitor_tick(
            now=t0 + 10.0, stall_abort_s=4.0, shed_enabled=True,
        )
        self.assertEqual(counts["slow"], 0)
        self.assertEqual(counts["stall"], 0)
        for attempt in attempts:
            self.assertEqual(attempt.abort_reason, "")
        for attempt in attempts:
            coord.end_attempt(attempt)

    def test_single_fast_peer_still_sheds_actual_slow_outliers(self):
        root, coord, parts, attempts = _make_wave_coordinator()
        self._roots.append(root)
        t0 = 1000.0
        coord.best_link_rate = 8 * 1024 * 1024
        slow = attempts[:3]
        fast = attempts[3]
        for part, attempt in zip(parts[:3], slow):
            _seed_low_recent_speed(part, attempt, t0)
        fast.note_progress(4 * 1024 * 1024, now=t0 + 9.0)
        fast.note_progress(4 * 1024 * 1024, now=t0 + 10.0)
        counts = coord.monitor_tick(
            now=t0 + 10.0, stall_abort_s=4.0, shed_enabled=True,
        )
        self.assertEqual(counts["slow"], 3)
        self.assertEqual(counts["stall"], 0)
        for attempt in slow:
            self.assertEqual(attempt.abort_reason, "slow")
        self.assertEqual(fast.abort_reason, "")
        for attempt in attempts:
            coord.end_attempt(attempt)


class TransferSessionContinuityTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="n13-t10-session-"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _make_handler(self):
        payload = DATA
        state = {"truncated": False}
        lock = threading.Lock()

        class TruncateOnceHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                rng = self.headers.get("Range")
                if rng:
                    a, b = rng.split("=", 1)[1].split("-", 1)
                    start = int(a)
                    end = int(b) if b else len(payload) - 1
                    body = payload[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range",
                                     f"bytes {start}-{end}/{len(payload)}")
                else:
                    body = payload
                    self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", '"turn10-v1"')
                do_truncate = False
                if len(body) > 1024:
                    with lock:
                        if not state["truncated"]:
                            state["truncated"] = True
                            do_truncate = True
                self.end_headers()
                try:
                    if do_truncate:
                        self.wfile.write(body[:65536])
                        self.wfile.flush()
                        self.close_connection = True
                        try:
                            self.connection.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        return
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self.close_connection = True

        return TruncateOnceHandler, state

    def _run(self, supports_range: bool, num_threads: int):
        handler, state = self._make_handler()
        pre = _pre_analysis(len(DATA), supports_range=supports_range)
        cfg = _make_config(
            connection_mode="manual",
            num_threads=num_threads,
            max_retries=4,
            min_part_size=1024 * 1024,
        )
        ctrl = DownloadController(cfg, SessionManager(cfg), show_progress=False)
        probe = ctrl.session.probe_session
        calls = []
        original = ctrl.smart_request

        def spy(url, headers, *args, **kwargs):
            calls.append(kwargs.get("session"))
            return original(url, headers, *args, **kwargs)

        ctrl.smart_request = spy
        with TestServer(handler) as srv:
            ok = ctrl.download_file(srv.url, self.dir, pre_analysis=pre)
        out_path = self.dir / "file.bin"
        out = out_path.read_bytes() if out_path.exists() else b""
        return ok, out, ctrl, probe, calls, state

    def test_ranged_retry_and_layout_probes_share_one_session(self):
        ok, out, ctrl, probe, calls, state = self._run(
            supports_range=True, num_threads=3,
        )
        self.assertTrue(ok, ctrl.last_error)
        self.assertEqual(out, DATA)
        self.assertTrue(state["truncated"], "the partial first response did not occur")
        # Transfer attempts (including the post-first-byte retry) and layout
        # verification probes must all use the same warm transport session.
        self.assertGreaterEqual(len(calls), 4)
        self.assertTrue(all(session is probe for session in calls), calls)

    def test_single_stream_resume_retry_uses_same_session(self):
        ok, out, ctrl, probe, calls, state = self._run(
            supports_range=False, num_threads=1,
        )
        self.assertTrue(ok, ctrl.last_error)
        self.assertEqual(out, DATA)
        self.assertTrue(state["truncated"], "the partial first response did not occur")
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(all(session is probe for session in calls), calls)


class WarmVerificationConnectionReuseTest(unittest.TestCase):
    def test_verification_probes_reuse_warm_transport_pool(self):
        from tools.engine_lab.lab_server import LabScenario, LabServerController

        scenario = LabScenario(
            data_size=16 * 1024 * 1024,
            per_conn_bps=8 * 1024 * 1024,
        )
        out = Path(tempfile.mkdtemp(prefix="n13-t10-reuse-"))
        try:
            with LabServerController(scenario) as srv:
                cfg = _make_config(
                    connection_mode="auto", smart_max_connections=8,
                )
                cfg.block_private_urls = False
                ctrl = DownloadController(cfg, SessionManager(cfg), show_progress=False)
                ok = ctrl.download_file(
                    srv.url, out,
                    verify_checksum=True, expected_hash=scenario.sha256,
                )
                stats = dict(scenario.stats)
            self.assertTrue(ok, getattr(ctrl, "last_error", ""))
            saved = out / "file.bin"
            self.assertEqual(hashlib.sha256(saved.read_bytes()).hexdigest(),
                             scenario.sha256)
            self.assertIsNotNone(ctrl.last_report)
            self.assertEqual(ctrl.last_report.integrity, "verified")
            # 8 transfer ranges + 8 verification probes must not create a
            # second pool of 8 TCP connections.
            self.assertGreaterEqual(len(stats.get("requests", [])), 11)
            self.assertLessEqual(
                stats.get("opened_conns", 0), 10,
                f"{stats.get('opened_conns')} connections opened",
            )
        finally:
            shutil.rmtree(out, ignore_errors=True)


class EarlyAbortOnEntityConflictTest(unittest.TestCase):
    def test_entity_conflict_aborts_inflight_ranges_before_fallback(self):
        payload_v1 = DATA
        payload_v2 = bytes((b ^ 0x5A) for b in DATA)
        state = {"ranged_count": 0, "slow_bytes_sent": 0}
        lock = threading.Lock()

        class SlowV1ThenV2Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                rng = self.headers.get("Range")
                slow = False
                if rng:
                    a, b = rng.split("=", 1)[1].split("-", 1)
                    start = int(a)
                    end = int(b) if b else len(payload_v1) - 1
                    with lock:
                        state["ranged_count"] += 1
                        first = state["ranged_count"] == 1
                    if first:
                        body = payload_v1[start:end + 1]
                        etag = '"v1"'
                        slow = True
                    else:
                        body = payload_v2[start:end + 1]
                        etag = '"v2"'
                    self.send_response(206)
                    self.send_header(
                        "Content-Range", f"bytes {start}-{end}/{len(payload_v1)}"
                    )
                else:
                    body = payload_v2
                    etag = '"v2"'
                    self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", etag)
                self.end_headers()
                try:
                    if slow:
                        sent = 0
                        for offset in range(0, len(body), 32768):
                            chunk = body[offset:offset + 32768]
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            sent += len(chunk)
                            with lock:
                                state["slow_bytes_sent"] = sent
                            time.sleep(0.05)
                    else:
                        self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self.close_connection = True

        out = Path(tempfile.mkdtemp(prefix="n13-t10-abort-"))
        try:
            pre = _pre_analysis(len(DATA), supports_range=True)
            cfg = _make_config(
                connection_mode="manual", num_threads=4,
                min_part_size=512 * 1024, max_retries=3,
            )
            ctrl = DownloadController(cfg, SessionManager(cfg), show_progress=False)
            started = time.monotonic()
            with TestServer(SlowV1ThenV2Handler) as srv:
                ok = ctrl.download_file(srv.url, out, pre_analysis=pre)
            elapsed = time.monotonic() - started
            saved = out / "file.bin"
            data = saved.read_bytes() if saved.exists() else b""
            report = ctrl.last_report
        finally:
            shutil.rmtree(out, ignore_errors=True)
        self.assertTrue(ok, ctrl.last_error)
        self.assertEqual(data, payload_v2)
        self.assertEqual(hashlib.sha256(data).hexdigest(),
                         hashlib.sha256(payload_v2).hexdigest())
        self.assertGreaterEqual(state["ranged_count"], 2)
        # A non-aborted slow range would stream ~1.3 MB over ~2 s.  The whole
        # download (fast single-stream fallback included) must finish promptly
        # with only a small prefix of the doomed slow range transferred.
        self.assertLess(elapsed, 2.0, f"fallback waited for slow range ({elapsed:.2f}s)")
        self.assertLess(state["slow_bytes_sent"], 1024 * 1024)
        self.assertIsNotNone(report)
        self.assertEqual(report.strategy, "single-stream")
        self.assertEqual(report.counters.get("watchdog_aborts", 0), 0)


if __name__ == "__main__":
    unittest.main()
