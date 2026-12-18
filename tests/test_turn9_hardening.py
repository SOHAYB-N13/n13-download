"""Turn-9 reliability, integrity and entity-validation regression matrix.

Every case is deterministic against local HTTP servers and verifies exact
SHA-256 content.  Hostile servers are never allowed to produce a reported
success with mixed or corrupted bytes.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.download import (
    DownloadController,
    _EntityGuard,
    _resume_validator_verdict,
    _validate_ranged_response,
)
from core.parts import build_direct_parts
from core.session import SessionManager
from core.state import DownloadState
from tests.helpers import DATA, TestServer, test_config as _make_config


SOURCE_SHA = hashlib.sha256(DATA).hexdigest()


def _pre_analysis(total_size, supports_range=False, filename="file.bin"):
    return SimpleNamespace(
        ok=True, total_size=total_size, supports_range=supports_range,
        filename=filename, error="", final_url="", probe_seconds=0.01,
    )


def _cfg(**overrides):
    return _make_config(**overrides)


class EntityValidatorSemanticsTest(unittest.TestCase):
    def test_strong_etag_match_wins_over_last_modified_difference(self):
        guard = _EntityGuard(etag='"v1"', last_modified="Mon")
        self.assertTrue(guard.observe({"ETag": '"v1"', "Last-Modified": "Tue"}))
        self.assertFalse(guard.changed)
        self.assertTrue(guard.strong_identity_verified)

    def test_different_strong_etag_conflicts(self):
        guard = _EntityGuard(etag='"v1"')
        self.assertFalse(guard.observe({"ETag": '"v2"'}))
        self.assertTrue(guard.changed)
        self.assertFalse(guard.strong_identity_verified)

    def test_weak_etag_is_never_strong_identity(self):
        guard = _EntityGuard(etag='W/"v1"')
        self.assertTrue(guard.observe({"ETag": 'W/"v1"'}))
        self.assertFalse(guard.changed)
        self.assertFalse(guard.strong_identity_verified)
        self.assertFalse(guard.observe({"ETag": 'W/"v2"'}))
        self.assertTrue(guard.changed)

    def test_strong_and_weak_mismatch_conflicts(self):
        guard = _EntityGuard(etag='"v1"')
        self.assertFalse(guard.observe({"ETag": 'W/"v1"'}))
        self.assertTrue(guard.changed)

    def test_last_modified_fallback_and_missing_validators(self):
        guard = _EntityGuard(last_modified="Mon")
        self.assertTrue(guard.observe({"Last-Modified": "Mon"}))
        self.assertFalse(guard.changed)
        self.assertFalse(guard.observe({"Last-Modified": "Tue"}))
        self.assertTrue(guard.changed)

    def test_origin_change_conflicts_even_with_same_etag(self):
        guard = _EntityGuard()
        self.assertTrue(guard.observe(
            {"ETag": '"v1"'},
            final_url="https://a.example/file.bin",
        ))
        self.assertFalse(guard.observe(
            {"ETag": '"v1"'},
            final_url="https://b.example/file.bin",
        ))
        self.assertTrue(guard.changed)
        self.assertTrue(guard.origin_changed)

    def test_resume_verdict_cases(self):
        self.assertEqual(
            _resume_validator_verdict('"v1"', "Mon", '"v1"', "Tue"), "strong"
        )
        self.assertEqual(
            _resume_validator_verdict('"v1"', "", '"v2"', ""), "conflict"
        )
        self.assertEqual(
            _resume_validator_verdict('W/"v1"', "", 'W/"v1"', ""), "weak"
        )
        self.assertEqual(
            _resume_validator_verdict("", "Mon", "", "Tue"), "conflict"
        )
        self.assertEqual(
            _resume_validator_verdict("", "", "", ""), "unknown"
        )


class StateValidationTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="n13-state-"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _save_raw(self, data):
        path = self.dir / "file.bin.dlstate"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _base_parts(self, total=1000):
        return [{
            "index": 0, "start": 0, "end": total - 1,
            "path": str(self.dir / "file.bin.part0"),
            "done": False, "shared": False, "written": 0,
        }]

    def test_corrupt_json_rejected(self):
        path = self.dir / "file.bin.dlstate"
        path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(DownloadState(path).load())

    def test_gap_overlap_out_of_bounds_duplicate_index_and_bad_types_rejected(self):
        total = 100
        cases = [
            [
                {"index": 0, "start": 0, "end": 49, "path": "a", "done": False, "shared": False, "written": 0},
                {"index": 1, "start": 51, "end": 99, "path": "b", "done": False, "shared": False, "written": 0},
            ],
            [
                {"index": 0, "start": 0, "end": 60, "path": "a", "done": False, "shared": False, "written": 0},
                {"index": 1, "start": 60, "end": 99, "path": "b", "done": False, "shared": False, "written": 0},
            ],
            [{"index": 0, "start": 0, "end": 100, "path": "a", "done": False, "shared": False, "written": 0}],
            [
                {"index": 0, "start": 0, "end": 49, "path": "a", "done": False, "shared": False, "written": 0},
                {"index": 0, "start": 50, "end": 99, "path": "b", "done": False, "shared": False, "written": 0},
            ],
            [{"index": 0, "start": "0", "end": 99, "path": "a", "done": False, "shared": False, "written": 0}],
            [{"index": 0, "start": 0, "end": 99, "path": "a", "done": False, "shared": False, "written": 1000}],
        ]
        for parts in cases:
            with self.subTest(parts=parts):
                path = self._save_raw({
                    "url": "http://example/file.bin", "total_size": total,
                    "num_threads": 1, "layout": "parts", "parts": parts,
                })
                self.assertIsNone(DownloadState(path).load())

    def test_valid_parts_and_single_roundtrip_with_final_url(self):
        path = self._save_raw({
            "url": "http://example/file.bin", "total_size": 1000,
            "num_threads": 1, "layout": "parts",
            "etag": '"v1"', "last_modified": "Mon",
            "final_url": "https://cdn.example/file.bin",
            "parts": self._base_parts(1000),
        })
        loaded = DownloadState(path).load()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.final_url, "https://cdn.example/file.bin")
        self.assertEqual(loaded.etag, '"v1"')

        path = self._save_raw({
            "url": "http://example/file.bin", "total_size": 123,
            "num_threads": 1, "layout": "single", "parts": [],
            "etag": 'W/"v1"', "final_url": "https://cdn.example/file.bin",
        })
        loaded = DownloadState(path).load()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.layout, "single")
        self.assertEqual(loaded.total_size, 123)


class _ResponseStub:
    def __init__(self, status, headers):
        self.status_code = status
        self.headers = headers


class RangeValidationTest(unittest.TestCase):
    def test_accepts_valid_larger_server_range(self):
        resp = _ResponseStub(206, {
            "Content-Range": "bytes 0-99/1000",
            "Content-Length": "100",
        })
        self.assertEqual(
            _validate_ranged_response(resp, 0, 49, 1000), (True, "")
        )

    def test_rejects_short_end_bad_length_wrong_total_and_compression(self):
        cases = [
            (206, {"Content-Range": "bytes 0-40/1000", "Content-Length": "41"}, 0, 99, 1000),
            (206, {"Content-Range": "bytes 0-49/1000", "Content-Length": "51"}, 0, 49, 1000),
            (206, {"Content-Range": "bytes 0-49/999", "Content-Length": "50"}, 0, 49, 1000),
            (206, {"Content-Range": "bytes 0-49/1000", "Content-Encoding": "gzip", "Content-Length": "50"}, 0, 49, 1000),
            (206, {"Content-Range": "bytes 5-54/1000", "Content-Length": "50"}, 0, 49, 1000),
            (200, {"Content-Range": "bytes 0-49/1000", "Content-Length": "50"}, 0, 49, 1000),
        ]
        for status, headers, start, end, total in cases:
            with self.subTest(headers=headers):
                ok, err = _validate_ranged_response(
                    _ResponseStub(status, headers), start, end, total
                )
                self.assertFalse(ok)
                self.assertTrue(err)


class RangedHandlerBase(BaseHTTPRequestHandler):
    total = len(DATA)
    etag = '"abc123"'

    def log_message(self, *args):
        pass

    def send_response(self, code, message=None):
        self.send_response_only(code, message)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(self.total))
        if self.etag:
            self.send_header("ETag", self.etag)
        self.end_headers()

    def payload_for(self, start, end):
        return DATA[start:end + 1]

    def do_GET(self):
        rng = self.headers.get("Range")
        if rng:
            a, b = rng.split("=", 1)[1].split("-", 1)
            start = int(a)
            end = int(b) if b else self.total - 1
            body = self.payload_for(start, end)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{self.total}")
        else:
            body = DATA
            self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        if self.etag:
            self.send_header("ETag", self.etag)
        self.end_headers()
        self.wfile.write(body)


class WrongLaterPartHandler(RangedHandlerBase):
    def payload_for(self, start, end):
        body = DATA[start:end + 1]
        if start >= self.total // 2:
            body = bytes([body[0] ^ 0xFF]) + body[1:]
        return body


class PerRangeETagSameContent(RangedHandlerBase):
    def do_GET(self):
        rng = self.headers.get("Range")
        if rng:
            a, b = rng.split("=", 1)[1].split("-", 1)
            start = int(a)
            end = int(b) if b else self.total - 1
            body = DATA[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{self.total}")
            tag = '"v1"' if start < self.total // 2 else '"v2"'
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", tag)
            self.end_headers()
            self.wfile.write(body)
            return
        self.do_full()

    def do_full(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(DATA)))
        self.send_header("ETag", '"v1"')
        self.end_headers()
        self.wfile.write(DATA)


class PerRangeETagConflictingContent(PerRangeETagSameContent):
    def do_GET(self):
        rng = self.headers.get("Range")
        if rng:
            a, b = rng.split("=", 1)[1].split("-", 1)
            start = int(a)
            end = int(b) if b else self.total - 1
            body = DATA[start:end + 1]
            if start >= self.total // 2:
                body = bytes((x ^ 0xFF) for x in body)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{self.total}")
            tag = '"v1"' if start < self.total // 2 else '"v2"'
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", tag)
            self.end_headers()
            self.wfile.write(body)
            return
        self.do_full()


class WeakETagVaryingHandler(RangedHandlerBase):
    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(self.total))
        self.send_header("ETag", 'W/"v1"')
        self.end_headers()

    def do_GET(self):
        rng = self.headers.get("Range")
        if rng:
            a, b = rng.split("=", 1)[1].split("-", 1)
            start = int(a)
            end = int(b) if b else self.total - 1
            body = DATA[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{self.total}")
            tag = 'W/"v1"' if start < self.total // 2 else 'W/"v2"'
        else:
            body = DATA
            self.send_response(200)
            tag = 'W/"v1"'
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", tag)
        self.end_headers()
        self.wfile.write(body)


class StrongSameLastModifiedVaryingHandler(RangedHandlerBase):
    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(self.total))
        self.send_header("ETag", '"v1"')
        self.send_header("Last-Modified", "Mon")
        self.end_headers()

    def do_GET(self):
        rng = self.headers.get("Range")
        if rng:
            a, b = rng.split("=", 1)[1].split("-", 1)
            start = int(a)
            end = int(b) if b else self.total - 1
            body = DATA[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{self.total}")
            lm = "Mon" if start < self.total // 2 else "Tue"
        else:
            body = DATA
            self.send_response(200)
            lm = "Mon"
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", '"v1"')
        self.send_header("Last-Modified", lm)
        self.end_headers()
        self.wfile.write(body)


class ShortContentRangeHandler(RangedHandlerBase):
    def do_GET(self):
        rng = self.headers.get("Range")
        if not rng:
            body = DATA
            self.send_response(200)
        else:
            a, b = rng.split("=", 1)[1].split("-", 1)
            start = int(a)
            end = int(b) if b else self.total - 1
            short_end = min(end, start + 999, self.total - 1)
            body = DATA[start:short_end + 1]
            self.send_response(206)
            self.send_header(
                "Content-Range", f"bytes {start}-{short_end}/{self.total}"
            )
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", '"abc123"')
        self.end_headers()
        self.wfile.write(body)


class Range416Handler(RangedHandlerBase):
    def do_GET(self):
        if self.headers.get("Range"):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{self.total}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = DATA
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", '"abc123"')
        self.end_headers()
        self.wfile.write(body)


class IntegrityHardeningIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="n13-t9-"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _download(self, handler_cls, *, pre=None, **cfg_kw):
        cfg = _cfg(**cfg_kw)
        ctl = DownloadController(cfg, SessionManager(cfg), show_progress=False)
        with TestServer(handler_cls) as srv:
            ok = ctl.download_file(srv.url, self.dir, pre_analysis=pre)
        out = (self.dir / "file.bin").read_bytes() if (self.dir / "file.bin").exists() else b""
        return ok, out, ctl, srv

    def test_stale_part_and_corrupt_state_cleaned_before_fresh_plan(self):
        wrong = bytes((b ^ 0xFF) for b in DATA)
        (self.dir / "file.bin.part0").write_bytes(wrong)
        (self.dir / "file.bin.dlstate").write_text("{not json", encoding="utf-8")
        ok, out, ctl, _ = self._download(
            RangedHandlerBase, connection_mode="manual", num_threads=1,
            max_retries=2,
        )
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(out, DATA)

    def test_valid_state_for_other_url_cleans_stale_part(self):
        wrong = bytes((b ^ 0xFF) for b in DATA)
        part = self.dir / "file.bin.part0"
        part.write_bytes(wrong)
        state = {
            "url": "http://other.example/file.bin",
            "total_size": len(DATA), "num_threads": 1, "layout": "parts",
            "parts": [{
                "index": 0, "start": 0, "end": len(DATA) - 1,
                "path": str(part), "done": False, "shared": False, "written": 0,
            }],
        }
        (self.dir / "file.bin.dlstate").write_text(json.dumps(state), encoding="utf-8")
        ok, out, ctl, _ = self._download(
            RangedHandlerBase, connection_mode="manual", num_threads=1,
            max_retries=2,
        )
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(out, DATA)

    def test_later_segment_corruption_is_rejected_and_not_left_as_success(self):
        ok, out, ctl, _ = self._download(
            WrongLaterPartHandler, connection_mode="manual", num_threads=4,
            min_part_size=1024 * 1024, max_retries=2,
        )
        self.assertFalse(ok)
        self.assertNotEqual(out, DATA)
        self.assertFalse((self.dir / "file.bin").exists(), "corrupt final file left behind")
        self.assertIn("Integrity check failed", ctl.last_error)

    def test_identical_strong_etag_with_inconsistent_last_modified_stays_ranged(self):
        ok, out, ctl, _ = self._download(
            StrongSameLastModifiedVaryingHandler, connection_mode="manual",
            num_threads=4, min_part_size=1024 * 1024, max_retries=2,
        )
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(hashlib.sha256(out).hexdigest(), SOURCE_SHA)
        self.assertEqual(ctl.last_report.strategy, "ranged")

    def test_weak_etag_inconsistency_falls_back_conservatively(self):
        ok, out, ctl, _ = self._download(
            WeakETagVaryingHandler, connection_mode="manual", num_threads=4,
            min_part_size=1024 * 1024, max_retries=2,
        )
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(hashlib.sha256(out).hexdigest(), SOURCE_SHA)
        self.assertEqual(ctl.last_report.strategy, "single-stream")

    def test_checksum_backed_conflict_retains_safe_ranged_transfer(self):
        cfg = _cfg(connection_mode="manual", num_threads=4, min_part_size=1024 * 1024)
        ctl = DownloadController(cfg, SessionManager(cfg), show_progress=False)
        with TestServer(PerRangeETagSameContent) as srv:
            ok = ctl.download_file(
                srv.url, self.dir, verify_checksum=True, expected_hash=SOURCE_SHA
            )
        self.assertTrue(ok, ctl.last_error)
        out = (self.dir / "file.bin").read_bytes()
        self.assertEqual(hashlib.sha256(out).hexdigest(), SOURCE_SHA)
        self.assertEqual(ctl.last_report.strategy, "ranged")
        self.assertEqual(ctl.last_report.verification_scope, "structural+checksum")

    def test_checksum_conflict_falls_back_to_single_stream_and_verifies(self):
        cfg = _cfg(connection_mode="manual", num_threads=4, min_part_size=1024 * 1024)
        ctl = DownloadController(cfg, SessionManager(cfg), show_progress=False)
        with TestServer(PerRangeETagConflictingContent) as srv:
            ok = ctl.download_file(
                srv.url, self.dir, verify_checksum=True, expected_hash=SOURCE_SHA
            )
        self.assertTrue(ok, ctl.last_error)
        out = (self.dir / "file.bin").read_bytes()
        self.assertEqual(hashlib.sha256(out).hexdigest(), SOURCE_SHA)
        self.assertEqual(ctl.last_report.strategy, "single-stream")
        self.assertEqual(ctl.last_report.verification_scope, "structural+checksum")
        self.assertEqual(ctl.last_error, "")

    def test_short_content_range_end_falls_back_safely(self):
        ok, out, ctl, _ = self._download(
            ShortContentRangeHandler, connection_mode="manual", num_threads=4,
            min_part_size=1024 * 1024, max_retries=2,
        )
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(hashlib.sha256(out).hexdigest(), SOURCE_SHA)

    def test_http_416_on_ranges_falls_back_safely(self):
        ok, out, ctl, _ = self._download(
            Range416Handler, connection_mode="manual", num_threads=4,
            min_part_size=1024 * 1024, max_retries=2,
        )
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(hashlib.sha256(out).hexdigest(), SOURCE_SHA)

    def test_entity_change_during_ranged_transfer_never_mixes_versions(self):
        MutableVersionRangedHandler.version = "v1"
        MutableVersionRangedHandler.gets = 0
        cfg = _cfg(connection_mode="manual", num_threads=4,
                   min_part_size=1024 * 1024, max_retries=3)
        ctl = DownloadController(cfg, SessionManager(cfg), show_progress=False)
        pre = _pre_analysis(len(DATA), supports_range=True)
        with TestServer(MutableVersionRangedHandler) as srv:
            ok = ctl.download_file(srv.url, self.dir, pre_analysis=pre)
        out = (self.dir / "file.bin").read_bytes()
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(out, MutableVersionRangedHandler.new_payload)
        self.assertEqual(ctl.last_report.strategy, "single-stream")

    def test_stale_valid_direct_state_wrong_prefix_without_validators_restarts(self):
        cfg = _cfg(connection_mode="manual", num_threads=4,
                   min_part_size=1024 * 1024, max_retries=2)
        parts = build_direct_parts(len(DATA), 4, self.dir / "file.bin",
                                   1024 * 1024)
        wrong = bytes((b ^ 0xFF) for b in DATA[:1000])
        (self.dir / "file.bin").write_bytes(wrong)
        parts[0].written = 1000
        for part in parts[1:]:
            part.written = 0
        with TestServer(RangedHandlerBase) as srv:
            state = DownloadState(self.dir / "file.bin.dlstate")
            state.save(srv.url, len(DATA), parts, 4, layout="direct")
            ctl = DownloadController(cfg, SessionManager(cfg), show_progress=False)
            ok = ctl.download_file(srv.url, self.dir)
        out = (self.dir / "file.bin").read_bytes()
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(hashlib.sha256(out).hexdigest(), SOURCE_SHA)

    def test_stale_valid_direct_state_identical_prefix_without_validators_resumes(self):
        cfg = _cfg(connection_mode="manual", num_threads=4,
                   min_part_size=1024 * 1024, max_retries=2)
        parts = build_direct_parts(len(DATA), 4, self.dir / "file.bin",
                                   1024 * 1024)
        (self.dir / "file.bin").write_bytes(DATA[:1000])
        parts[0].written = 1000
        for part in parts[1:]:
            part.written = 0
        messages = []
        with TestServer(RangedHandlerBase) as srv:
            state = DownloadState(self.dir / "file.bin.dlstate")
            state.save(srv.url, len(DATA), parts, 4, layout="direct")
            ctl = DownloadController(
                cfg, SessionManager(cfg), show_progress=False,
                console_print=lambda *a, **k: messages.append(str(a[0])),
            )
            ok = ctl.download_file(srv.url, self.dir)
        out = (self.dir / "file.bin").read_bytes()
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(hashlib.sha256(out).hexdigest(), SOURCE_SHA)
        self.assertTrue(any("overlap-verified" in m for m in messages), messages)


class RangeGetWithETagHandler(BaseHTTPRequestHandler):
    payload = b""
    etag = '"v1"'

    def log_message(self, *args):
        pass

    def send_response(self, code, message=None):
        self.send_response_only(code, message)

    def do_GET(self):
        rng = self.headers.get("Range")
        total = len(self.payload)
        if rng:
            a, b = rng.split("=", 1)[1].split("-", 1)
            start = int(a)
            end = int(b) if b else total - 1
            body = self.payload[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        else:
            body = self.payload
            self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        if self.etag:
            self.send_header("ETag", self.etag)
        self.end_headers()
        self.wfile.write(body)


class SingleStreamResumeIntegrityTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="n13-t9-single-"))
        self.old = DATA[:2 * 1024 * 1024]
        self.new = bytes((b ^ 0x5A) for b in self.old)
        self.total = len(self.old)
        self.half = self.total // 2

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, payload, etag='"v2"', initial_tmp=None, state_etag=None,
             state_exists=False, requests_log=None):
        class Handler(RangeGetWithETagHandler):
            pass
        Handler.payload = payload
        Handler.etag = etag
        if requests_log is not None:
            orig = Handler.do_GET

            def recording(handler, _orig=orig, _log=requests_log):
                _log.append(handler.headers.get("Range"))
                return _orig(handler)
            Handler.do_GET = recording
        if initial_tmp is not None:
            (self.dir / "file.bin.tmp").write_bytes(initial_tmp)
        pre = _pre_analysis(len(payload), supports_range=False)
        cfg = _cfg(connection_mode="manual", num_threads=1, max_retries=3)
        ctl = DownloadController(cfg, SessionManager(cfg), show_progress=False)
        with TestServer(Handler) as srv:
            if state_exists:
                DownloadState(self.dir / "file.bin.dlstate").save(
                    srv.url, len(payload), [], 1,
                    etag=state_etag or "", layout="single", final_url="",
                )
            ok = ctl.download_file(srv.url, self.dir, pre_analysis=pre)
        out = (self.dir / "file.bin").read_bytes() if (self.dir / "file.bin").exists() else b""
        return ok, out, ctl

    def test_stale_tmp_without_sidecar_is_discarded(self):
        ok, out, ctl = self._run(self.new, initial_tmp=self.old[:self.half])
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(out, self.new)

    def test_stale_tmp_with_old_strong_state_discarded_when_entity_changed(self):
        ok, out, ctl = self._run(
            self.new, initial_tmp=self.old[:self.half],
            state_exists=True, state_etag='"v1"',
        )
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(out, self.new)
        self.assertNotEqual(out[:self.half], self.old[:self.half])

    def test_no_validator_identical_prefix_overlap_resumes_suffix(self):
        log = []
        ok, out, ctl = self._run(
            self.old, etag="", initial_tmp=self.old[:self.half],
            state_exists=True, state_etag="", requests_log=log,
        )
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(out, self.old)
        self.assertIn(f"bytes={self.half}-", log)
        self.assertIsNotNone(log[0])

    def test_no_validator_conflicting_prefix_is_discarded(self):
        ok, out, ctl = self._run(
            self.new, etag="", initial_tmp=self.old[:self.half],
            state_exists=True, state_etag="",
        )
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(out, self.new)
        self.assertNotEqual(out[:self.half], self.old[:self.half])

    def test_resume_range_416_restarts_from_zero(self):
        old = self.old
        total = len(old)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send_response(self, code, message=None):
                self.send_response_only(code, message)

            def do_GET(self):
                if self.headers.get("Range"):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(total))
                self.end_headers()
                self.wfile.write(old)

        (self.dir / "file.bin.tmp").write_bytes(old[:total // 2])
        pre = _pre_analysis(total, supports_range=False)
        cfg = _cfg(connection_mode="manual", num_threads=1, max_retries=3)
        ctl = DownloadController(cfg, SessionManager(cfg), show_progress=False)
        with TestServer(Handler) as srv:
            DownloadState(self.dir / "file.bin.dlstate").save(
                srv.url, total, [], 1, layout="single", final_url="",
            )
            ok = ctl.download_file(srv.url, self.dir, pre_analysis=pre)
        out = (self.dir / "file.bin").read_bytes()
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(out, old)


class MutableVersionRangedHandler(RangedHandlerBase):
    """Switch from v1 to v2 after the first range GET response is built."""

    version = "v1"
    gets = 0
    lock = threading.Lock()
    new_payload = bytes((b ^ 0x5A) for b in DATA)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(self.total))
        self.send_header("ETag", '"v1"')
        self.end_headers()

    def do_GET(self):
        cls = type(self)
        with cls.lock:
            cls.gets += 1
            current = cls.version
            if current == "v1" and cls.gets >= 1:
                cls.version = "v2"
        payload = DATA if current == "v1" else cls.new_payload
        etag = '"v1"' if current == "v1" else '"v2"'
        rng = self.headers.get("Range")
        if rng:
            a, b = rng.split("=", 1)[1].split("-", 1)
            start = int(a)
            end = int(b) if b else self.total - 1
            body = payload[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{self.total}")
        else:
            body = payload
            self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.end_headers()
        self.wfile.write(body)


class _BackendHandler(BaseHTTPRequestHandler):
    payload = b""
    etag = ""

    def log_message(self, *args):
        pass

    def send_response(self, code, message=None):
        self.send_response_only(code, message)

    def do_GET(self):
        rng = self.headers.get("Range")
        total = len(self.payload)
        if rng:
            a, b = rng.split("=", 1)[1].split("-", 1)
            start = int(a)
            end = int(b) if b else total - 1
            body = self.payload[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        else:
            body = self.payload
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        if self.etag:
            self.send_header("ETag", self.etag)
        self.end_headers()
        self.wfile.write(body)


class RedirectOriginChangeIntegrationTest(unittest.TestCase):
    def test_origin_change_mid_transfer_never_mixes_backends(self):
        payload_a = DATA
        payload_b = bytes((b ^ 0xA5) for b in DATA)

        class BackendA(_BackendHandler):
            payload = payload_a
            etag = '"a"'

        class BackendB(_BackendHandler):
            payload = payload_b
            etag = '"b"'

        targets = []
        lock = threading.Lock()
        counter = [0]

        class Redirector(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                with lock:
                    target = targets[counter[0] % len(targets)]
                    counter[0] += 1
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()

        d = Path(tempfile.mkdtemp(prefix="n13-t9-redir-"))
        try:
            with TestServer(BackendA) as srv_a, TestServer(BackendB) as srv_b:
                targets[:] = [srv_a.url, srv_b.url]
                with TestServer(Redirector) as redir:
                    pre = _pre_analysis(len(DATA), supports_range=True)
                    cfg = _cfg(connection_mode="manual", num_threads=4,
                               min_part_size=1024 * 1024, max_retries=3)
                    ctl = DownloadController(cfg, SessionManager(cfg),
                                             show_progress=False)
                    ok = ctl.download_file(redir.url, d, pre_analysis=pre)
            out = (d / "file.bin").read_bytes() if (d / "file.bin").exists() else b""
            if ok:
                self.assertIn(out, (payload_a, payload_b))
            else:
                self.assertFalse((d / "file.bin").exists())
        finally:
            shutil.rmtree(d, ignore_errors=True)


class RetryClassificationTest(unittest.TestCase):
    def test_retryable_status_set(self):
        from core.download import _is_retryable_exception
        import requests as _requests

        for status in (408, 425, 429, 500, 502, 503, 504):
            resp = _ResponseStub(status, {})
            exc = _requests.HTTPError(response=resp)
            self.assertEqual(
                _is_retryable_exception(exc), (True, status), status
            )
        for status in (400, 401, 403, 404, 410, 416, 501):
            resp = _ResponseStub(status, {})
            exc = _requests.HTTPError(response=resp)
            self.assertEqual(
                _is_retryable_exception(exc), (False, status), status
            )


class MergeCancellationTest(unittest.TestCase):
    def test_merge_stops_cleanly_when_cancelled(self):
        from core.merge import merge_parts
        from core.parts import DownloadPart

        d = Path(tempfile.mkdtemp(prefix="n13-t9-merge-"))
        try:
            p0 = d / "blob.bin.part0"
            p1 = d / "blob.bin.part1"
            p0.write_bytes(b"AAAA")
            p1.write_bytes(b"BBBB")
            parts = [
                DownloadPart(index=0, start=0, end=3, path=p0),
                DownloadPart(index=1, start=4, end=7, path=p1),
            ]
            calls = [0]

            def stop():
                calls[0] += 1
                return calls[0] >= 2

            ok, err = merge_parts(
                parts, d / "blob.bin", 4, expected_size=8, should_stop=stop
            )
            self.assertFalse(ok)
            self.assertEqual(err, "Cancelled")
            self.assertFalse((d / "blob.bin").exists())
            self.assertFalse((d / "blob.bin.merging").exists())
            self.assertTrue(p0.exists() and p1.exists())
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
