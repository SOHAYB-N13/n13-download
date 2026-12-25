"""Compatibility tests for the modular download engine facade.

These pin the historical ``core.download`` import surface, signatures,
constants, class attributes and the ``_PART_WRITE_BUFFER`` override seam used
by ``tools/engine_bench.py``.
"""

from __future__ import annotations

import builtins
import inspect
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import core.download as dl
from config.settings import AppConfig
from core.analyzer import Analysis
from core.session import SessionManager
from tests.helpers import DATA, TestServer, TrueNoRangeHandler


class FacadeCompatibilityTest(unittest.TestCase):
    def test_public_and_internal_imports_are_identical_objects(self):
        from core.download_engine import (
            constants,
            controller,
            integrity,
            response,
            retry,
            types,
        )

        self.assertIs(dl.DownloadController, controller.DownloadController)
        self.assertIs(dl.download_file, controller.download_file)
        self.assertIs(dl.DownloadTimeline, types.DownloadTimeline)
        self.assertIs(dl.SegmentReport, types.SegmentReport)
        self.assertIs(dl.DownloadReport, types.DownloadReport)
        self.assertIs(dl._RangeState, integrity._RangeState)
        self.assertIs(dl._EntityGuard, integrity._EntityGuard)
        self.assertIs(dl._content_range_span, integrity._content_range_span)
        self.assertIs(dl._content_range_start, integrity._content_range_start)
        self.assertIs(dl._content_range_total, integrity._content_range_total)
        self.assertIs(
            dl._validate_ranged_response, integrity._validate_ranged_response
        )
        self.assertIs(
            dl._resume_validator_verdict, integrity._resume_validator_verdict
        )
        self.assertIs(dl._response_socket, response._response_socket)
        self.assertIs(dl._new_part_pool, response._new_part_pool)
        self.assertIs(dl._iter_response_fragments, response._iter_response_fragments)
        self.assertIs(dl._is_timeout_like, retry._is_timeout_like)
        self.assertIs(dl._is_retryable_exception, retry._is_retryable_exception)
        self.assertIs(dl._retry_after_seconds, retry._retry_after_seconds)
        self.assertIs(dl._retry_delay, retry._retry_delay)
        self.assertIs(dl._interruptible_sleep, retry._interruptible_sleep)
        self.assertEqual(dl.log.name, "n13")
        self.assertIs(dl.log, constants.log)

    def test_controller_class_attributes_and_staticmethods_preserved(self):
        self.assertEqual(
            dl.DownloadController._FAILURE_OUTCOMES,
            frozenset({"failed", "blocked", "merge-failed", "checksum-mismatch"}),
        )
        self.assertIsInstance(
            inspect.getattr_static(dl.DownloadController, "last_report"), property
        )
        for name in (
            "_fresh_metrics",
            "_notify_status",
            "_ctl_cancelled",
            "_ctl_wait",
            "_exception_response_url",
            "_collect_overlap_windows",
        ):
            self.assertIsInstance(
                inspect.getattr_static(dl.DownloadController, name),
                staticmethod,
                name,
            )

    def test_signatures_preserved(self):
        sig = inspect.signature(dl.download_file)
        self.assertEqual(
            list(sig.parameters),
            [
                "url",
                "directory",
                "config",
                "session_manager",
                "console_print",
                "verify_checksum",
                "expected_hash",
                "control",
                "pre_analysis",
                "path_callback",
                "smart_callback",
                "boost_mode",
                "boost_callback",
            ],
        )
        self.assertEqual(sig.parameters["boost_mode"].default, "")
        self.assertIsNone(sig.parameters["boost_callback"].default)

        ctrl_sig = inspect.signature(dl.DownloadController.download_file)
        self.assertEqual(
            list(ctrl_sig.parameters),
            [
                "self",
                "url",
                "directory",
                "verify_checksum",
                "expected_hash",
                "progress_callback",
                "control",
                "pre_analysis",
                "status_callback",
                "path_callback",
                "smart_callback",
                "boost_mode",
                "boost_callback",
            ],
        )
        self.assertEqual(ctrl_sig.parameters["boost_mode"].default, "")
        self.assertIsNone(ctrl_sig.parameters["boost_callback"].default)

        init_sig = inspect.signature(dl.DownloadController.__init__)
        self.assertEqual(
            list(init_sig.parameters),
            [
                "self",
                "config",
                "session_manager",
                "console_print",
                "show_progress",
                "rate_limiter",
            ],
        )
        part_sig = inspect.signature(dl.DownloadController.download_part)
        self.assertIn("boost_router", part_sig.parameters)
        self.assertIn("refresh_url", part_sig.parameters)
        single_sig = inspect.signature(dl.DownloadController.single_thread_download)
        self.assertEqual(
            list(single_sig.parameters),
            [
                "self",
                "url",
                "file_path",
                "ledger",
                "control",
                "meter",
                "verify_checksum",
                "expected_hash",
                "expected_size",
            ],
        )

    def test_constants_exported_with_expected_values(self):
        self.assertEqual(dl._PROGRESS_FLUSH_THRESHOLD, 256 * 1024)
        self.assertEqual(dl._CALLBACK_INTERVAL, 0.05)
        self.assertEqual(dl._PROGRESS_FLUSH_INTERVAL, 0.10)
        self.assertEqual(dl._READ_SLICE, 512 * 1024)
        self.assertEqual(dl._PART_WRITE_BATCH, 512 * 1024)
        self.assertEqual(dl._PART_FLUSH_INTERVAL, 0.2)
        self.assertEqual(dl._PART_WRITE_BUFFER, 1024 * 1024)
        self.assertEqual(dl._STARTUP_TOTAL_BUDGET, 20.0)
        self.assertEqual(dl._STARTUP_BUDGET_MARGIN, 5.0)
        self.assertEqual(dl._STARTUP_MAX_ATTEMPTS, 4)
        self.assertEqual(dl._STARTUP_MAX_BACKOFF, 1.0)
        self.assertEqual(dl._RETRY_AFTER_CAP, 60.0)
        self.assertEqual(dl._STARTUP_RETRY_BASE, 0.5)
        self.assertEqual(dl._STARTUP_RETRY_CAP, 2.0)
        self.assertEqual(dl._DOWNLOAD_TIMEOUT, (30, 120))
        self.assertEqual(dl.STALL_TIMEOUT, 20.0)
        self.assertEqual(dl._STALL_RETRY_DELAY, 0.5)
        self.assertEqual(dl._RESUME_RETRY_BASE, 0.25)
        self.assertEqual(
            dl._RETRYABLE_STATUS,
            frozenset({408, 425, 429, 500, 502, 503, 504}),
        )
        self.assertEqual(
            dl._FATAL_STATUS,
            frozenset(range(400, 500)) - dl._RETRYABLE_STATUS,
        )

    def test_controller_instantiates_and_reports_none_initially(self):
        cfg = AppConfig()
        session = SessionManager(cfg)
        try:
            ctrl = dl.DownloadController(cfg, session, show_progress=False)
            self.assertIsNone(ctrl.last_report)
        finally:
            session.close()

    def test_part_scheduler_lazy_response_socket_import(self):
        from core.part_scheduler import _sock_shutdown

        class FakeSock:
            def __init__(self):
                self.shutdown_calls = []
                self.closed = False

            def shutdown(self, how):
                self.shutdown_calls.append(how)

            def close(self):
                self.closed = True

        class Raw:
            class _connection:
                pass

        raw = Raw()
        sock = FakeSock()
        raw._connection.sock = sock
        response = type("Resp", (), {"raw": raw})()
        self.assertTrue(_sock_shutdown(response))
        self.assertEqual(sock.shutdown_calls, [2])
        if sys.platform == "win32":
            self.assertTrue(sock.closed)

    def test_part_write_buffer_override_seam(self):
        from core.download_engine.constants import part_write_buffer

        original = dl._PART_WRITE_BUFFER
        try:
            dl._PART_WRITE_BUFFER = 256 * 1024
            self.assertEqual(part_write_buffer(), 256 * 1024)
        finally:
            dl._PART_WRITE_BUFFER = original
        self.assertEqual(part_write_buffer(), original)

    def test_single_stream_uses_overridden_write_buffer(self):
        tmp = Path(tempfile.mkdtemp(prefix="n13-compat-buf-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg = AppConfig()
        cfg.block_private_urls = False
        cfg.connection_mode = "manual"
        cfg.num_threads = 1
        cfg.verify_size = True
        cfg.max_retries = 2
        original = dl._PART_WRITE_BUFFER
        seen: list[int] = []
        real_open = builtins.open

        def spy(file, mode="r", *args, **kwargs):
            if "buffering" in kwargs and str(file).endswith(".tmp"):
                seen.append(kwargs["buffering"])
            return real_open(file, mode, *args, **kwargs)

        try:
            dl._PART_WRITE_BUFFER = 256 * 1024
            with TestServer(TrueNoRangeHandler) as srv:
                analysis = Analysis(
                    ok=True,
                    total_size=len(DATA),
                    supports_range=False,
                    filename="file.bin",
                    final_url=srv.url,
                    url=srv.url,
                )
                ctrl = dl.DownloadController(
                    cfg, SessionManager(cfg), show_progress=False
                )
                with patch("builtins.open", side_effect=spy):
                    ok = ctrl.download_file(srv.url, tmp, pre_analysis=analysis)
            self.assertTrue(ok)
            self.assertIn(256 * 1024, seen)
        finally:
            dl._PART_WRITE_BUFFER = original


if __name__ == "__main__":
    unittest.main()
