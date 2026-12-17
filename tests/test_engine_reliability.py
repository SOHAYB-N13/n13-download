"""Reliability tests: retry ownership, cancellation, integrity scope, throttle."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests

from config.settings import AppConfig
from core.budget import ConnectionBudget, ConnectionMeter
from core.control import TaskControl
from core.download import DownloadController
from core.optimizer import ConnectionGovernor
from core.parts import DownloadPart
from core.progress import ProgressLedger
from core.rate_limit import OriginRateLimiter
from core.session import SessionManager
from core.speed import SpeedTracker
from core.throttle import BandwidthLimiter, sync_limiter_from_config
from tests.helpers import (
    DATA,
    RangeHandler,
    TestServer,
    TrueNoRangeHandler,
)
from tests.test_rate_limit import _RateRangeHandler

SMALL = os.urandom(256 * 1024 + 13)
SMALL_SHA = hashlib.sha256(SMALL).hexdigest()


def _cfg(**overrides) -> AppConfig:
    cfg = AppConfig()
    cfg.block_private_urls = False
    cfg.connection_mode = "manual"
    cfg.num_threads = 1
    cfg.verify_size = True
    cfg.max_retries = 3
    cfg.retry_delay = 0.02
    cfg.retry_backoff = 2.0
    cfg.retry_max_delay = 0.2
    cfg.retry_jitter = 0.0
    cfg.chunk_size = 32 * 1024
    cfg.min_part_size = 64 * 1024
    cfg.startup_read_timeout = 2.0
    cfg.startup_max_attempts = 4
    cfg.stall_timeout = 2.0
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _limiter() -> OriginRateLimiter:
    return OriginRateLimiter(
        default_cooldown=0.2, recovery_window=0.0,
        resume_spacing=0.0, max_cooldown=1.0, clock=time.monotonic,
    )


class TransportRetryOwnershipTest(unittest.TestCase):
    def test_both_transports_have_zero_hidden_urllib3_retries(self):
        cfg = _cfg()
        manager = SessionManager(cfg)
        for sess in (manager.session, manager.probe_session):
            for scheme in ("http://", "https://"):
                retry = sess.adapters[scheme].max_retries
                self.assertEqual(retry.total, 0)
                self.assertEqual(retry.connect, 0)
                self.assertEqual(retry.read, 0)
                self.assertEqual(retry.status, 0)
                self.assertEqual(retry.redirect, 0)
                self.assertEqual(retry.other, 0)
        manager.close()

    def test_smart_request_does_not_multiply_read_timeout(self):
        class SlowHeaders(BaseHTTPRequestHandler):
            count = 0
            lock = threading.Lock()

            def log_message(self, *args):
                pass

            def do_GET(self):
                with SlowHeaders.lock:
                    SlowHeaders.count += 1
                time.sleep(0.5)
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except OSError:
                    pass

        SlowHeaders.count = 0
        cfg = _cfg()
        ctl = DownloadController(
            cfg, SessionManager(cfg), show_progress=False,
            rate_limiter=_limiter(),
        )
        with TestServer(SlowHeaders) as srv:
            started = time.monotonic()
            with self.assertRaises(requests.RequestException):
                ctl.smart_request(
                    srv.url, headers={"Accept": "*/*"},
                    timeout=(0.5, 0.12), stream=True,
                )
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.40, "read timeout was retried internally")
        self.assertEqual(SlowHeaders.count, 1)
        self.assertEqual(ctl._counters_snapshot()["application_requests"], 1)
        self.assertEqual(ctl._counters_snapshot()["transport_retries"], 0)


class CancellationAndSlotsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="n13-rel-"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_connection_governor_cancel_while_waiting_keeps_accounting(self):
        governor = ConnectionGovernor(1)
        self.assertTrue(governor.acquire())
        stop = threading.Event()
        result = {}

        def waiter():
            started = time.monotonic()
            result["ok"] = governor.acquire(stop.is_set)
            result["elapsed"] = time.monotonic() - started

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.08)
        stop.set()
        t.join(1.5)
        self.assertFalse(result.get("ok"))
        self.assertLess(result.get("elapsed", 9), 0.7)
        self.assertEqual(governor.active, 1, "cancelled waiter released a slot it never held")
        governor.release()
        self.assertEqual(governor.active, 0)
        self.assertTrue(governor.acquire())
        governor.release()
        self.assertEqual(governor.active, 0)

    def test_connection_budget_cancel_while_waiting_keeps_accounting(self):
        budget = ConnectionBudget(1)
        self.assertTrue(budget.acquire())
        stop = threading.Event()
        result = {}

        def waiter():
            started = time.monotonic()
            result["ok"] = budget.acquire(stop.is_set)
            result["elapsed"] = time.monotonic() - started

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.08)
        stop.set()
        t.join(1.5)
        self.assertFalse(result.get("ok"))
        self.assertLess(result.get("elapsed", 9), 0.7)
        self.assertEqual(budget.active, 1)
        budget.release()
        self.assertEqual(budget.active, 0)
        self.assertTrue(budget.acquire())
        budget.release()
        self.assertEqual(budget.active, 0)

    def test_download_part_cancel_waiting_for_budget_releases_nothing(self):
        cfg = _cfg()
        ctl = DownloadController(
            cfg, SessionManager(cfg), show_progress=False,
            rate_limiter=_limiter(),
        )
        budget = ConnectionBudget(1)
        ctl._budget = budget
        self.assertTrue(budget.acquire())      # main holds the only slot
        part = DownloadPart(
            index=0, start=0, end=99,
            path=self.dir / "file.bin.part0",
        )
        meter = ConnectionMeter()
        control = TaskControl()
        result = {}

        def run():
            result["ok"] = ctl.download_part(
                "http://127.0.0.1:9/file.bin", part, None, None,
                ProgressLedger(), SpeedTracker(), 100, control=control,
                meter=meter, optimizer=None,
            )

        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.1)
        cancelling = time.monotonic()
        control.cancel()
        t.join(2.0)
        self.assertFalse(result.get("ok"))
        self.assertLess(time.monotonic() - cancelling, 0.8)
        self.assertEqual(meter.peak, 0, "cancelled waiter entered the meter")
        self.assertEqual(budget.active, 1, "caller's held slot was released")
        budget.release()
        self.assertEqual(budget.active, 0)

    def test_download_part_cancel_waiting_for_governor_releases_nothing(self):
        cfg = _cfg()
        ctl = DownloadController(
            cfg, SessionManager(cfg), show_progress=False,
            rate_limiter=_limiter(),
        )
        governor = ConnectionGovernor(1)
        self.assertTrue(governor.acquire())
        part = DownloadPart(
            index=1, start=0, end=99,
            path=self.dir / "file.bin.part1",
        )
        meter = ConnectionMeter()
        control = TaskControl()
        result = {}

        def run():
            result["ok"] = ctl.download_part(
                "http://127.0.0.1:9/file.bin", part, None, None,
                ProgressLedger(), SpeedTracker(), 100, control=control,
                meter=meter, optimizer=None, slot_governor=governor,
            )

        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.1)
        cancelling = time.monotonic()
        control.cancel()
        t.join(2.0)
        self.assertFalse(result.get("ok"))
        self.assertLess(time.monotonic() - cancelling, 0.8)
        self.assertEqual(governor.active, 1)
        self.assertEqual(meter.peak, 0)
        self.assertEqual(ctl._budget.active, 0)
        governor.release()
        self.assertEqual(governor.active, 0)


class VerificationReportingTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="n13-report-"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _ctl(self, **overrides):
        cfg = _cfg(**overrides)
        return DownloadController(
            cfg, SessionManager(cfg), show_progress=False,
            rate_limiter=_limiter(),
        )

    def test_structural_only_scope_is_explicit(self):
        ctl = self._ctl(num_threads=2, min_part_size=64 * 1024)
        with TestServer(RangeHandler) as srv:
            ok = ctl.download_file(srv.url, self.dir / "s", control=TaskControl())
        self.assertTrue(ok, ctl.last_error)
        report = ctl.last_report
        self.assertEqual(report.integrity, "verified")
        self.assertEqual(report.verification_scope, "structural")
        self.assertFalse(report.checksum_verified)
        counters = report.counters
        for key in ("application_requests", "transport_retries",
                    "connection_failures", "timeouts",
                    "http_status_retries", "range_retries",
                    "stall_resumes", "redirect_hops", "origin_cooldowns",
                    "origin_wait_ms", "rate_limit_responses"):
            self.assertIn(key, counters)
        self.assertEqual(counters["transport_retries"], 0)

    def test_verified_checksum_scope_is_structural_plus_checksum(self):
        expected = hashlib.sha256(DATA).hexdigest()
        ctl = self._ctl(num_threads=2, min_part_size=64 * 1024)
        with TestServer(RangeHandler) as srv:
            ok = ctl.download_file(
                srv.url, self.dir / "c", verify_checksum=True,
                expected_hash=expected, control=TaskControl(),
            )
        self.assertTrue(ok, ctl.last_error)
        report = ctl.last_report
        self.assertEqual(report.integrity, "verified")
        self.assertEqual(report.verification_scope, "structural+checksum")
        self.assertTrue(report.checksum_verified)

    def test_disabled_size_verification_without_checksum_is_unverifiable(self):
        ctl = self._ctl(verify_size=False, num_threads=2, min_part_size=64 * 1024)
        with TestServer(RangeHandler) as srv:
            ok = ctl.download_file(srv.url, self.dir / "u", control=TaskControl())
        self.assertTrue(ok, ctl.last_error)
        report = ctl.last_report
        self.assertEqual(report.integrity, "unverifiable")
        self.assertEqual(report.verification_scope, "none")
        self.assertFalse(report.checksum_verified)

    def test_single_stream_path_honours_expected_checksum(self):
        expected = hashlib.sha256(DATA).hexdigest()
        ctl = self._ctl(connection_mode="manual", num_threads=1)
        with TestServer(TrueNoRangeHandler) as srv:
            ok = ctl.download_file(
                srv.url, self.dir / "single-ok", verify_checksum=True,
                expected_hash=expected, control=TaskControl(),
            )
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(
            hashlib.sha256((self.dir / "single-ok" / "file.bin").read_bytes()).hexdigest(),
            expected,
        )
        self.assertTrue(ctl.last_report.checksum_verified)
        self.assertEqual(ctl.last_report.verification_scope, "structural+checksum")
        self.assertEqual(ctl.last_report.bytes_written, len(DATA))
        self.assertEqual(len(ctl.last_report.segments), 1)
        self.assertTrue(ctl.last_report.segments[0].complete)

    def test_single_stream_path_rejects_wrong_checksum(self):
        wrong = "0" * 64
        ctl = self._ctl(connection_mode="manual", num_threads=1)
        with TestServer(TrueNoRangeHandler) as srv:
            ok = ctl.download_file(
                srv.url, self.dir / "single-bad", verify_checksum=True,
                expected_hash=wrong, control=TaskControl(),
            )
        self.assertFalse(ok)
        self.assertIn("Checksum mismatch", ctl.last_error)
        self.assertFalse((self.dir / "single-bad" / "file.bin").exists())
        self.assertEqual(ctl.last_report.integrity, "failed")


class SingleStreamRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="n13-single-"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_truncated_single_stream_resumes_and_matches_bytes(self):
        payload = SMALL
        total = len(payload)
        half = total // 2

        class TruncateThenRange(BaseHTTPRequestHandler):
            gets = 0

            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(total))
                self.end_headers()

            def do_GET(self):
                type(self).gets += 1
                rng = self.headers.get("Range")
                if rng:
                    start = int(rng.split("=", 1)[1].split("-")[0])
                    body = payload[start:]
                    self.send_response(206)
                    self.send_header(
                        "Content-Range", f"bytes {start}-{total - 1}/{total}"
                    )
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(total))
                self.end_headers()
                self.wfile.write(payload[:half])
                self.wfile.flush()
                self.close_connection = True

        cfg = _cfg(connection_mode="manual", num_threads=1, max_retries=3)
        ctl = DownloadController(
            cfg, SessionManager(cfg), show_progress=False,
            rate_limiter=_limiter(),
        )
        with TestServer(TruncateThenRange) as srv:
            ok = ctl.download_file(srv.url, self.dir / "resume", control=TaskControl())
        self.assertTrue(ok, ctl.last_error)
        saved = self.dir / "resume" / "file.bin"
        self.assertEqual(saved.read_bytes(), payload)
        self.assertEqual(ctl.last_report.integrity, "verified")
        self.assertEqual(ctl.last_report.verification_scope, "structural")
        self.assertGreaterEqual(TruncateThenRange.gets, 2)

    def test_single_stream_restarts_when_remote_validator_changes(self):
        old = SMALL
        new = bytes((b ^ 0x5A) for b in SMALL)
        total = len(old)
        half = total // 2

        class MutableSingleHandler(BaseHTTPRequestHandler):
            version = 1
            gets = 0

            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(total))
                self.send_header("ETag", '"v1"' if type(self).version == 1 else '"v2"')
                self.end_headers()

            def do_GET(self):
                cls = type(self)
                cls.gets += 1
                body = old if cls.version == 1 else new
                etag = '"v1"' if cls.version == 1 else '"v2"'
                send = body[:half] if cls.version == 1 else body
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(total))
                self.send_header("ETag", etag)
                self.end_headers()
                try:
                    self.wfile.write(send)
                    self.wfile.flush()
                    if cls.version == 1:
                        cls.version = 2
                        self.close_connection = True
                except (BrokenPipeError, ConnectionResetError):
                    pass

        cfg = _cfg(connection_mode="manual", num_threads=1, max_retries=4)
        ctl = DownloadController(
            cfg, SessionManager(cfg), show_progress=False,
            rate_limiter=_limiter(),
        )
        with TestServer(MutableSingleHandler) as srv:
            ok = ctl.download_file(srv.url, self.dir / "changed", control=TaskControl())
        self.assertTrue(ok, ctl.last_error)
        saved = self.dir / "changed" / "file.bin"
        self.assertEqual(saved.read_bytes(), new, "mixed two remote versions")
        self.assertEqual(hashlib.sha256(saved.read_bytes()).hexdigest(),
                         hashlib.sha256(new).hexdigest())
        self.assertGreaterEqual(MutableSingleHandler.gets, 2)

    def test_single_stream_restarts_once_when_remote_size_changes(self):
        """A changed length must reset retained state and fetch the new entity."""
        old = SMALL
        new = SMALL + b"N13-new-version-tail"
        old_total = len(old)
        new_total = len(new)
        half = old_total // 2

        class GrowingSingleHandler(BaseHTTPRequestHandler):
            version = 1
            gets = 0

            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(new_total))
                self.end_headers()

            def do_GET(self):
                cls = type(self)
                cls.gets += 1
                if cls.version == 1:
                    cls.version = 2
                    self.send_response(200)
                    self.send_header("Content-Length", str(old_total))
                    self.end_headers()
                    try:
                        self.wfile.write(old[:half])
                        self.wfile.flush()
                        self.close_connection = True
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    return
                rng = self.headers.get("Range")
                if rng:
                    start = int(rng.split("=", 1)[1].split("-")[0])
                    body = new[start:]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{new_total - 1}/{new_total}")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(new_total))
                self.end_headers()
                self.wfile.write(new)

        cfg = _cfg(connection_mode="manual", num_threads=1, max_retries=4)
        ctl = DownloadController(
            cfg, SessionManager(cfg), show_progress=False,
            rate_limiter=_limiter(),
        )
        with TestServer(GrowingSingleHandler) as srv:
            ok = ctl.download_file(srv.url, self.dir / "grown", control=TaskControl())
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual((self.dir / "grown" / "file.bin").read_bytes(), new)
        self.assertEqual(ctl.last_report.integrity, "verified")
        self.assertGreaterEqual(GrowingSingleHandler.gets, 3)


class ThrottleReliabilityTest(unittest.TestCase):
    def test_concurrent_consumers_share_one_cap(self):
        limiter = BandwidthLimiter(512 * 1024)
        # Shared bucket: first 384 KiB fits in the 512 KiB burst, the second
        # 384 KiB must wait for refill; total time must reflect one cap, not 2x.
        start = time.monotonic()
        first = threading.Thread(target=lambda: limiter.consume(384 * 1024))
        first.start()
        first.join(1.0)
        second = threading.Thread(target=lambda: limiter.consume(384 * 1024))
        second.start()
        second.join(3.0)
        elapsed = time.monotonic() - start
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertGreaterEqual(elapsed, 0.35)
        self.assertLess(elapsed, 1.5)

    def test_global_cap_changes_are_picked_up_by_running_controller(self):
        cfg = _cfg(max_speed_bps=0)
        ctl = DownloadController(
            cfg, SessionManager(cfg), show_progress=False,
            rate_limiter=_limiter(),
        )

        class DummyOptimizer:
            limited = None

            def set_speed_limited(self, value):
                self.limited = value

        opt = DummyOptimizer()
        ctl._active_optimizer = opt
        try:
            ctl._throttle(1)
            self.assertIsNone(ctl._limiter)
            # Runtime settings change: the controller's config and the shared
            # limiter are updated together (as UI settings changes do).
            cfg.max_speed_bps = 256 * 1024
            sync_limiter_from_config(cfg)
            ctl._throttle(1)
            self.assertIsNotNone(ctl._limiter)
            self.assertEqual(ctl._limiter.max_rate, 256 * 1024)
            self.assertTrue(opt.limited)
            cfg.max_speed_bps = 0
            sync_limiter_from_config(cfg)
            ctl._throttle(1)
            self.assertIsNone(ctl._limiter)
            self.assertFalse(opt.limited)
        finally:
            cfg.max_speed_bps = 0
            sync_limiter_from_config(cfg)

    def test_raising_limit_while_sleeping_shortens_remaining_wait(self):
        limiter = BandwidthLimiter(1024 * 1024)
        limiter._tokens = 0.0
        limiter._burst = 1024 * 1024
        result = {}

        def run():
            started = time.monotonic()
            limiter.consume(256 * 1024)
            result["elapsed"] = time.monotonic() - started

        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.03)
        limiter.update_limit(4 * 1024 * 1024)
        t.join(2.0)
        self.assertFalse(t.is_alive())
        self.assertGreater(result.get("elapsed", 0.0), 0.03)
        self.assertLess(result.get("elapsed", 9.0), 0.18)

    def test_lowering_limit_while_sleeping_stretches_remaining_wait(self):
        limiter = BandwidthLimiter(4 * 1024 * 1024)
        limiter._tokens = 0.0
        limiter._burst = 4 * 1024 * 1024
        result = {}

        def run():
            started = time.monotonic()
            limiter.consume(256 * 1024)
            result["elapsed"] = time.monotonic() - started

        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.02)
        limiter.update_limit(512 * 1024)
        t.join(2.0)
        self.assertFalse(t.is_alive())
        self.assertGreater(result.get("elapsed", 0.0), 0.25)

    def test_cancelled_consumers_do_not_leak_token_debt(self):
        limiter = BandwidthLimiter(32 * 1024)
        limiter._tokens = 0.0
        limiter._burst = 32 * 1024
        stop = threading.Event()
        result = {}

        def run():
            started = time.monotonic()
            limiter.consume(64 * 1024, should_stop=stop.is_set)
            result["elapsed"] = time.monotonic() - started

        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.05)
        stop.set()
        t.join(1.0)
        self.assertFalse(t.is_alive())
        self.assertLess(result.get("elapsed", 9.0), 0.5)
        self.assertGreaterEqual(limiter._tokens, 0.0)


if __name__ == "__main__":
    unittest.main()
