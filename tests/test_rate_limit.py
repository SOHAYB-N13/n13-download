"""HTTP 429, Retry-After, origin cooldown and governor race reliability tests.

Deterministic unit tests use an injectable clock; integration tests use a
controlled local Range server with scripted 429 responses and short cooldowns.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import AppConfig
from core.budget import ConnectionBudget, ConnectionMeter
from core.control import TaskControl
from core.download import (
    DownloadController,
    _EntityGuard,
    _RangeState,
)
from core.optimizer import ConnectionGovernor
from core.parts import DownloadPart
from core.probe import probe_with_headers
from core.progress import ProgressLedger
from core.rate_limit import (
    OriginRateLimiter,
    get_origin_rate_limiter,
    parse_retry_after,
    reset_origin_rate_limiter,
    retry_after_from_headers,
)
from core.session import SessionManager
from core.speed import SpeedTracker
from tests.helpers import TestServer

PAYLOAD = os.urandom(512 * 1024 + 97)
PAYLOAD_SHA = hashlib.sha256(PAYLOAD).hexdigest()


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _cfg(**overrides) -> AppConfig:
    cfg = AppConfig()
    cfg.block_private_urls = False
    cfg.connection_mode = "manual"
    cfg.num_threads = 1
    cfg.verify_size = True
    cfg.max_retries = 4
    cfg.retry_delay = 0.02
    cfg.retry_backoff = 2.0
    cfg.retry_max_delay = 0.2
    cfg.retry_jitter = 0.0
    cfg.chunk_size = 64 * 1024
    cfg.min_part_size = 64 * 1024
    cfg.startup_read_timeout = 2.0
    cfg.startup_max_attempts = 4
    cfg.stall_timeout = 2.0
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _limiter(**overrides) -> OriginRateLimiter:
    kwargs = dict(
        default_cooldown=1.0,
        recovery_window=0.0,
        resume_spacing=0.0,
        max_cooldown=3.0,
        clock=time.monotonic,
    )
    kwargs.update(overrides)
    return OriginRateLimiter(**kwargs)


def _controller(cfg: AppConfig, limiter: OriginRateLimiter) -> DownloadController:
    return DownloadController(
        cfg, SessionManager(cfg), show_progress=False, rate_limiter=limiter
    )


class _RateRangeHandler(BaseHTTPRequestHandler):
    """Scriptable Range server with per-response 429 plans (thread-safe)."""

    lock = threading.Lock()
    plan: list = []
    head_plan: list = []
    retry_after = None
    events: list = []
    get_count = 0
    head_count = 0
    payload = PAYLOAD
    start_path = None
    final_path = "/file.bin"

    @classmethod
    def reset(cls, *, plan=None, head_plan=None, retry_after=None,
              payload=None, start_path=None, final_path="/file.bin"):
        cls.lock = threading.Lock()
        cls.plan = list(plan or [])
        cls.head_plan = list(head_plan or [])
        cls.retry_after = retry_after
        cls.events = []
        cls.get_count = 0
        cls.head_count = 0
        if payload is not None:
            cls.payload = payload
        cls.start_path = start_path
        cls.final_path = final_path

    def log_message(self, *args):
        pass

    def send_response(self, code, message=None):
        self.send_response_only(code, message)

    def _take_plan(self, kind: str):
        cls = type(self)
        with cls.lock:
            if kind == "GET":
                cls.get_count += 1
                item = cls.plan.pop(0) if cls.plan else "ok"
            else:
                cls.head_count += 1
                item = cls.head_plan.pop(0) if cls.head_plan else "ok"
            if isinstance(item, tuple):
                status, extra_headers = item[0], dict(item[1])
            else:
                status = 200 if item == "ok" else item
                extra_headers = {}
            if status == 429 and not extra_headers and cls.retry_after is not None:
                extra_headers["Retry-After"] = str(cls.retry_after)
            cls.events.append(
                [time.monotonic(), kind, self.path,
                 self.headers.get("Range"), status]
            )
            return status, extra_headers

    def _send_plan_error(self, status: int, extra_headers: dict) -> None:
        cls = type(self)
        body = b"rate limited" if status == 429 else b"error"
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        for key, value in extra_headers.items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _redirect(self) -> None:
        cls = type(self)
        with cls.lock:
            cls.events.append(
                [time.monotonic(), "REDIRECT", self.path,
                 self.headers.get("Range"), 302]
            )
        self.send_response(302)
        self.send_header("Location", cls.final_path)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        cls = type(self)
        if cls.start_path and self.path == cls.start_path:
            self._redirect()
            return
        status, extra = self._take_plan("HEAD")
        if status != 200:
            self._send_plan_error(status, extra)
            return
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(cls.payload)))
        self.send_header("ETag", '"rl-v1"')
        self.end_headers()

    def do_GET(self):
        cls = type(self)
        if cls.start_path and self.path == cls.start_path:
            self._redirect()
            return
        status, extra = self._take_plan("GET")
        if status != 200:
            self._send_plan_error(status, extra)
            return
        rng = self.headers.get("Range")
        payload = cls.payload
        if rng and rng.startswith("bytes="):
            spec = rng.split("=", 1)[1]
            first, _, last = spec.partition("-")
            start = int(first)
            end = int(last) if last else len(payload) - 1
            end = min(end, len(payload) - 1)
            body = payload[start:end + 1]
            self.send_response(206)
            self.send_header(
                "Content-Range", f"bytes {start}-{end}/{len(payload)}"
            )
        else:
            start, end, body = 0, len(payload) - 1, payload
            self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", '"rl-v1"')
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _unused(self):
        pass


class RetryAfterParsingTest(unittest.TestCase):
    def test_delta_seconds_and_zero(self):
        self.assertEqual(parse_retry_after("12"), 12.0)
        self.assertEqual(parse_retry_after(" 0 "), 0.0)

    def test_http_date_future_and_past(self):
        now = 1_700_000_000.0
        future = formatdate(now + 30, usegmt=True)
        value = parse_retry_after(future, now=now)
        self.assertIsNotNone(value)
        self.assertAlmostEqual(value, 30.0, delta=1.0)
        past = formatdate(now - 60, usegmt=True)
        self.assertEqual(parse_retry_after(past, now=now), 0.0)

    def test_malformed_negative_empty_finite(self):
        for raw in (None, "", "   ", "soon", "-5", "NaN", "inf", "1.5"):
            self.assertIsNone(parse_retry_after(raw), raw)

    def test_header_lookup_is_case_insensitive(self):
        self.assertEqual(
            retry_after_from_headers({"RETRY-AFTER": "7"}), 7.0
        )
        self.assertIsNone(retry_after_from_headers({}))


class OriginRateLimiterUnitTest(unittest.TestCase):
    def test_missing_invalid_and_huge_values_are_safe(self):
        clock = FakeClock()
        limiter = OriginRateLimiter(
            default_cooldown=5.0, max_cooldown=60.0, clock=clock
        )
        self.assertEqual(
            limiter.note_rate_limit("https://a.test/x", None), 5.0
        )
        clock.advance(1.0)
        # Invalid numeric fall back to the default, never crash or go negative.
        self.assertEqual(
            limiter.note_rate_limit("https://b.test/x", float("nan")), 5.0
        )
        self.assertEqual(
            limiter.note_rate_limit("https://c.test/x", 10_000.0), 60.0
        )
        self.assertGreaterEqual(
            limiter.gate_remaining("https://c.test/x"), 60.0
        )

    def test_later_events_only_extend_cooldown(self):
        clock = FakeClock()
        limiter = OriginRateLimiter(clock=clock, recovery_window=0.0)
        url = "https://extend.test/file"
        limiter.note_rate_limit(url, 10.0)
        limiter.note_rate_limit(url, 2.0)   # must not shorten the quiet period
        self.assertEqual(limiter.state(url).cooldown_until, 1010.0)
        clock.advance(5.0)
        limiter.note_rate_limit(url, 8.0)   # extends from 1005 to 1013
        self.assertEqual(limiter.state(url).cooldown_until, 1013.0)
        self.assertEqual(limiter.state(url).events, 3)

    def test_origins_are_isolated(self):
        clock = FakeClock()
        limiter = OriginRateLimiter(clock=clock, recovery_window=0.0)
        a = "https://a.test/x"
        b = "http://a.test:80/x"
        c = "https://a.test:8443/x"
        limiter.note_rate_limit(a, 30.0)
        self.assertGreater(limiter.gate_remaining(a), 0.0)
        self.assertEqual(limiter.gate_remaining(b), 0.0)
        self.assertEqual(limiter.gate_remaining(c), 0.0)
        self.assertEqual(limiter.claim_probe(b), 0.0)
        self.assertEqual(limiter.claim_probe(c), 0.0)

    def test_recovery_staggers_probes_and_state_expires(self):
        clock = FakeClock()
        limiter = OriginRateLimiter(
            clock=clock, default_cooldown=5.0,
            recovery_window=10.0, resume_spacing=0.25, resume_probes=2,
            max_cooldown=60.0,
        )
        url = "https://recover.test/f"
        limiter.note_rate_limit(url, None)
        self.assertEqual(limiter.claim_probe(url), 5.0)  # still in cooldown
        clock.advance(5.0)
        self.assertEqual(limiter.claim_probe(url), 0.0)  # first probe allowed
        self.assertAlmostEqual(limiter.claim_probe(url), 0.25)
        clock.advance(0.25)
        self.assertEqual(limiter.claim_probe(url), 0.0)  # second/final staggered probe
        self.assertEqual(limiter.claim_probe(url), 0.0)  # ramp done -> normal pacing
        self.assertIsNotNone(limiter.state(url))
        clock.advance(10.0)  # past recovery window
        self.assertIsNone(limiter.state(url))
        self.assertEqual(limiter.claim_probe(url), 0.0)

    def test_wait_is_cancellable_and_wakes_on_extension(self):
        limiter = OriginRateLimiter(
            default_cooldown=0.3, recovery_window=0.0, max_cooldown=2.0
        )
        url = "https://wait.test/x"
        limiter.note_rate_limit(url, 0.3)
        stop = threading.Event()
        result = {}

        def waiter():
            started = time.monotonic()
            result["ok"] = limiter.wait_until_cooldown(
                url, should_stop=stop.is_set, poll=0.05
            )
            result["elapsed"] = time.monotonic() - started

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.08)
        stop.set()
        t.join(2.0)
        self.assertFalse(result.get("ok"))
        self.assertLess(result.get("elapsed", 9.0), 0.8)

        # Extension wakes a waiting thread and pushes its return past the new
        # deadline rather than allowing the original deadline to fire early.
        limiter.clear()
        limiter.note_rate_limit(url, 0.15)
        result.clear()

        def waiter2():
            started = time.monotonic()
            result["ok"] = limiter.wait_until_cooldown(url, poll=0.05)
            result["elapsed"] = time.monotonic() - started

        t2 = threading.Thread(target=waiter2)
        t2.start()
        time.sleep(0.05)
        limiter.note_rate_limit(url, 0.25)  # new deadline ~0.30 from start
        t2.join(2.0)
        self.assertTrue(result.get("ok"))
        self.assertGreaterEqual(result.get("elapsed", 0.0), 0.22)

    def test_entries_are_bounded_and_expired_entries_purged(self):
        clock = FakeClock()
        limiter = OriginRateLimiter(
            clock=clock, default_cooldown=5.0, recovery_window=0.0,
            max_entries=2,
        )
        for i in range(5):
            limiter.note_rate_limit(f"https://h{i}.test/x", 5.0)
        self.assertLessEqual(limiter.active_origins(), 2)
        self.assertIsNotNone(limiter.state("https://h4.test/x"))
        clock.advance(6.0)
        self.assertEqual(limiter.active_origins(), 0)


class RateLimitIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="n13-rl-"))
        reset_origin_rate_limiter()

    def tearDown(self):
        reset_origin_rate_limiter()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _download(self, ctl, url, name="case"):
        out = self.dir / name
        ok = ctl.download_file(url, out, control=TaskControl())
        return ok, out / "file.bin"

    def test_429_retry_after_seconds_recovers_and_counters_are_observable(self):
        class H(_RateRangeHandler):
            pass

        H.reset(plan=[(429, {"Retry-After": "1"}), "ok"])
        limiter = _limiter(default_cooldown=1.0)
        cfg = _cfg(num_threads=1)
        ctl = _controller(cfg, limiter)
        with TestServer(H) as srv:
            started = time.monotonic()
            ok = ctl.download_file(srv.url, self.dir / "a", control=TaskControl())
            elapsed = time.monotonic() - started
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual((self.dir / "a" / "file.bin").read_bytes(), PAYLOAD)
        self.assertGreaterEqual(elapsed, 0.75, "Retry-After was not honoured")
        self.assertGreaterEqual(H.get_count, 2)
        self.assertEqual(H.get_count, 2, "unexpected retry amplification")
        report = ctl.last_report
        self.assertEqual(report.verification_scope, "structural")
        self.assertFalse(report.checksum_verified)
        self.assertGreaterEqual(report.counters["http_status_retries"], 1)
        self.assertGreaterEqual(report.counters["rate_limit_responses"], 1)
        self.assertGreaterEqual(report.counters["origin_cooldowns"], 1)
        self.assertEqual(report.counters["transport_retries"], 0)
        self.assertEqual(ctl._budget.active, 0)

    def test_concurrent_workers_429_do_not_storm_and_slots_release(self):
        class H(_RateRangeHandler):
            pass

        H.reset(plan=[(429, {"Retry-After": "1"}),
                      (429, {"Retry-After": "1"}), "ok", "ok"])
        limiter = _limiter(default_cooldown=1.0, recovery_window=0.2,
                           resume_spacing=0.15)
        cfg = _cfg(num_threads=2, min_part_size=128 * 1024)
        ctl = _controller(cfg, limiter)
        with TestServer(H) as srv:
            started = time.monotonic()
            ok = ctl.download_file(srv.url, self.dir / "b", control=TaskControl())
            elapsed = time.monotonic() - started
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual((self.dir / "b" / "file.bin").read_bytes(), PAYLOAD)
        self.assertEqual(H.get_count, 4, f"request log: {H.events}")
        get_events = [e for e in H.events if e[1] == "GET"]
        first_429 = min(e[0] for e in get_events if e[4] == 429)
        later = [e[0] for e in get_events if e[4] == 200]
        self.assertEqual(len(later), 2)
        self.assertTrue(
            all(t >= first_429 + 0.75 for t in later),
            f"retry burst bypassed cooldown: {get_events}",
        )
        self.assertGreaterEqual(elapsed, 0.75)
        self.assertLess(elapsed, 3.5)
        self.assertEqual(ctl._budget.active, 0)
        report = ctl.last_report
        self.assertEqual(report.counters["transport_retries"], 0)
        self.assertGreaterEqual(report.counters["http_status_retries"], 2)

    def test_shared_origin_cooldown_blocks_second_download(self):
        class H(_RateRangeHandler):
            pass

        H.reset(plan=[(429, {"Retry-After": "1"}), "ok", "ok"])
        limiter = _limiter(default_cooldown=1.0, recovery_window=0.1,
                           resume_spacing=0.1)
        with TestServer(H) as srv:
            ctl_a = _controller(_cfg(num_threads=1), limiter)
            ctl_b = _controller(_cfg(num_threads=1), limiter)
            res = {}

            def run_a():
                res["a"] = ctl_a.download_file(
                    srv.url, self.dir / "a", control=TaskControl()
                )

            t = threading.Thread(target=run_a)
            t.start()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with H.lock:
                    if any(e[4] == 429 for e in H.events):
                        break
                time.sleep(0.01)
            first_429 = next(e[0] for e in H.events if e[4] == 429)
            res["b"] = ctl_b.download_file(
                srv.url, self.dir / "b", control=TaskControl()
            )
            t.join(5.0)
        self.assertTrue(res.get("a"), ctl_a.last_error)
        self.assertTrue(res.get("b"), ctl_b.last_error)
        self.assertEqual((self.dir / "a" / "file.bin").read_bytes(), PAYLOAD)
        self.assertEqual((self.dir / "b" / "file.bin").read_bytes(), PAYLOAD)
        later = [
            e[0] for e in H.events
            if e[1] == "GET" and e[4] == 200
        ]
        self.assertTrue(later)
        self.assertTrue(
            all(t >= first_429 + 0.75 for t in later),
            f"second download bypassed shared cooldown: {H.events}",
        )
        self.assertEqual(ctl_a._budget.active, 0)
        self.assertEqual(ctl_b._budget.active, 0)

    def test_origin_isolation_second_origin_proceeds(self):
        class H1(_RateRangeHandler):
            pass

        class H2(_RateRangeHandler):
            pass

        H1.reset(plan=[(429, {"Retry-After": "1"}), "ok"])
        H2.reset()
        limiter = _limiter(default_cooldown=1.0)
        with TestServer(H1) as srv1, TestServer(H2) as srv2:
            ctl_a = _controller(_cfg(num_threads=1), limiter)
            res = {}

            def run_a():
                res["a"] = ctl_a.download_file(
                    srv1.url, self.dir / "a", control=TaskControl()
                )

            t = threading.Thread(target=run_a)
            t.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with H1.lock:
                    if any(e[4] == 429 for e in H1.events):
                        break
                time.sleep(0.01)
            ctl_b = _controller(_cfg(num_threads=1), limiter)
            started_b = time.monotonic()
            ok_b = ctl_b.download_file(
                srv2.url, self.dir / "b", control=TaskControl()
            )
            elapsed_b = time.monotonic() - started_b
            t.join(5.0)
        self.assertTrue(res.get("a"), ctl_a.last_error)
        self.assertTrue(ok_b, ctl_b.last_error)
        self.assertLess(elapsed_b, 0.8, "unrelated origin was blocked")
        self.assertEqual((self.dir / "b" / "file.bin").read_bytes(), PAYLOAD)

    def test_missing_and_invalid_retry_after_use_bounded_default(self):
        for label, extra in (("missing", None), ("invalid", {"Retry-After": "soon"})):
            class H(_RateRangeHandler):
                pass
            plan = [429, "ok"] if extra is None else [(429, extra), "ok"]
            H.reset(plan=plan)
            limiter = _limiter(default_cooldown=0.2, max_cooldown=1.0)
            ctl = _controller(_cfg(num_threads=1), limiter)
            with self.subTest(label=label):
                with TestServer(H) as srv:
                    started = time.monotonic()
                    ok = ctl.download_file(
                        srv.url, self.dir / label, control=TaskControl()
                    )
                    elapsed = time.monotonic() - started
                self.assertTrue(ok, ctl.last_error)
                self.assertEqual((self.dir / label / "file.bin").read_bytes(), PAYLOAD)
                self.assertGreaterEqual(elapsed, 0.14)
                self.assertLess(elapsed, 1.2)
                self.assertEqual(H.get_count, 2)

    def test_retry_after_http_date_is_honoured(self):
        class H(_RateRangeHandler):
            pass

        when = formatdate(time.time() + 2, usegmt=True)
        H.reset(plan=[(429, {"Retry-After": when}), "ok"])
        limiter = _limiter(default_cooldown=0.2, max_cooldown=5.0)
        ctl = _controller(_cfg(num_threads=1), limiter)
        with TestServer(H) as srv:
            started = time.monotonic()
            ok = ctl.download_file(srv.url, self.dir / "date", control=TaskControl())
            elapsed = time.monotonic() - started
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual((self.dir / "date" / "file.bin").read_bytes(), PAYLOAD)
        self.assertGreaterEqual(elapsed, 0.7)
        self.assertLess(elapsed, 3.5)

    def test_repeated_429_extends_cooldown_then_recovers(self):
        class H(_RateRangeHandler):
            pass

        H.reset(plan=[429, 429, "ok"])
        limiter = _limiter(default_cooldown=0.2, max_cooldown=1.0)
        ctl = _controller(_cfg(num_threads=1), limiter)
        with TestServer(H) as srv:
            started = time.monotonic()
            ok = ctl.download_file(srv.url, self.dir / "rep", control=TaskControl())
            elapsed = time.monotonic() - started
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual(H.get_count, 3)
        get_events = [e for e in H.events if e[1] == "GET"]
        first = get_events[0][0]
        second = get_events[1][0]
        third = get_events[2][0]
        self.assertGreaterEqual(second - first, 0.14)
        self.assertGreaterEqual(third - second, 0.14)
        self.assertGreaterEqual(elapsed, 0.28)
        self.assertLess(elapsed, 1.5)
        self.assertGreaterEqual(ctl.last_report.counters["rate_limit_responses"], 2)

    def test_cancellation_during_cooldown_is_prompt_and_leaks_no_slot(self):
        class H(_RateRangeHandler):
            pass

        H.reset(plan=[429])  # never reaches another response
        limiter = _limiter(default_cooldown=3.0)
        ctl = _controller(_cfg(num_threads=1), limiter)
        control = TaskControl()
        res = {}
        with TestServer(H) as srv:
            def run():
                res["ok"] = ctl.download_file(
                    srv.url, self.dir / "cancel", control=control
                )

            t = threading.Thread(target=run)
            t.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with H.lock:
                    if any(e[4] == 429 for e in H.events):
                        break
                time.sleep(0.01)
            time.sleep(0.1)
            cancelling = time.monotonic()
            control.cancel()
            t.join(2.0)
        self.assertFalse(res.get("ok"))
        self.assertLess(time.monotonic() - cancelling, 0.8)
        self.assertEqual(H.get_count, 1, "cancelled worker retried during cooldown")
        self.assertEqual(ctl._budget.active, 0)
        self.assertFalse(ctl.last_report.integrity == "verified")

    def test_waiting_governor_worker_does_not_bypass_429(self):
        class H(_RateRangeHandler):
            pass

        H.reset(plan=[(429, {"Retry-After": "1"}), "ok", "ok"])
        limiter = _limiter(default_cooldown=1.0)
        cfg = _cfg(num_threads=1)
        ctl = _controller(cfg, limiter)
        half = len(PAYLOAD) // 2
        part0 = DownloadPart(
            index=0, start=0, end=half - 1,
            path=self.dir / "file.bin.part0",
        )
        part1 = DownloadPart(
            index=1, start=half, end=len(PAYLOAD) - 1,
            path=self.dir / "file.bin.part1",
        )
        governor = ConnectionGovernor(1)
        meter = ConnectionMeter()
        range_state = _RangeState()
        guard = _EntityGuard()
        control = TaskControl()
        ledger = ProgressLedger()
        speed = SpeedTracker()
        results = {}

        with TestServer(H) as srv:
            barrier = threading.Barrier(2)

            def run_part(part):
                barrier.wait(2)
                results[part.index] = ctl.download_part(
                    srv.url, part, None, None, ledger, speed, len(PAYLOAD),
                    control=control, optimizer=None, range_state=range_state,
                    entity_guard=guard, meter=meter, slot_governor=governor,
                )

            threads = [
                threading.Thread(target=run_part, args=(p,)) for p in (part0, part1)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(8.0)
        self.assertEqual(results, {0: True, 1: True}, ctl.last_error)
        self.assertEqual(part0.path.read_bytes(), PAYLOAD[:half])
        self.assertEqual(part1.path.read_bytes(), PAYLOAD[half:])
        self.assertEqual(governor.active, 0)
        self.assertEqual(ctl._budget.active, 0)
        self.assertEqual(H.get_count, 3, H.events)
        get_events = [e for e in H.events if e[1] == "GET"]
        first_429 = next(e[0] for e in get_events if e[4] == 429)
        later = [e[0] for e in get_events if e[4] == 200]
        self.assertTrue(later)
        self.assertTrue(
            all(t >= first_429 + 0.75 for t in later),
            f"a worker waiting for the governor issued a request during cooldown: {get_events}",
        )

    def test_redirect_transfer_final_429_is_recorded_on_final_origin(self):
        class H(_RateRangeHandler):
            pass

        H.reset(plan=[(429, {"Retry-After": "1"}), "ok"],
                start_path="/start/file.bin", final_path="/file.bin")
        limiter = _limiter(default_cooldown=1.0)
        ctl = _controller(_cfg(num_threads=1), limiter)
        with TestServer(H) as srv:
            root = srv.url.rsplit("/", 1)[0]
            url = root + "/start/file.bin"
            ok = ctl.download_file(url, self.dir / "redir", control=TaskControl())
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual((self.dir / "redir" / "file.bin").read_bytes(), PAYLOAD)
        gets = [e for e in H.events if e[1] == "GET"]
        self.assertEqual(len(gets), 2)
        self.assertEqual(gets[0][2], "/file.bin")
        self.assertGreaterEqual(gets[1][0] - gets[0][0], 0.75)
        starts = [e for e in H.events if e[1] in ("HEAD", "REDIRECT")
                  and e[2] == "/start/file.bin"]
        self.assertEqual(len(starts), 1, "redirect chain walked more than once")
        self.assertEqual(ctl.last_report.counters["redirect_hops"], 0)
        self.assertGreaterEqual(ctl.last_report.counters["origin_cooldowns"], 1)

    def test_probe_429_on_redirect_final_keeps_final_origin_and_cooldown(self):
        class H(_RateRangeHandler):
            pass

        H.reset(head_plan=[(429, {"Retry-After": "1"})],
                start_path="/start/file.bin", final_path="/file.bin")
        limiter = _limiter(default_cooldown=1.0)
        ctl = _controller(_cfg(num_threads=1), limiter)
        with patch("core.probe.get_origin_rate_limiter", return_value=limiter):
            with TestServer(H) as srv:
                root = srv.url.rsplit("/", 1)[0]
                url = root + "/start/file.bin"
                started = time.monotonic()
                ok = ctl.download_file(url, self.dir / "probed", control=TaskControl())
                elapsed = time.monotonic() - started
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual((self.dir / "probed" / "file.bin").read_bytes(), PAYLOAD)
        self.assertGreaterEqual(elapsed, 0.75)
        heads = [e for e in H.events if e[1] == "HEAD" and e[2] == "/file.bin"]
        self.assertEqual(len(heads), 1)
        self.assertEqual(heads[0][4], 429)
        gets = [e for e in H.events if e[1] == "GET"]
        self.assertEqual(len(gets), 1)
        self.assertEqual(gets[0][2], "/file.bin")
        self.assertGreaterEqual(gets[0][0] - heads[0][0], 0.75)
        self.assertIsNone(limiter.state(root + "/file.bin"))

    def test_redirect_hop_waits_for_existing_final_origin_cooldown(self):
        class H(_RateRangeHandler):
            pass

        H.reset(start_path="/start/file.bin", final_path="/file.bin")
        limiter = _limiter(default_cooldown=1.0)
        ctl = _controller(_cfg(num_threads=1, max_retries=3), limiter)
        with TestServer(H) as srv:
            root = srv.url.rsplit("/", 1)[0]
            url = root + "/start/file.bin"
            final_url = root + "/file.bin"
            limiter.note_rate_limit(final_url, 0.6)
            with patch("core.probe.get_origin_rate_limiter",
                       return_value=limiter), \
                 patch("core.rate_limit.get_origin_rate_limiter",
                       return_value=limiter):
                started = time.monotonic()
                ok = ctl.download_file(
                    url, self.dir / "hop", control=TaskControl()
                )
                elapsed = time.monotonic() - started
                finished = time.monotonic()
        self.assertTrue(ok, ctl.last_error)
        self.assertEqual((self.dir / "hop" / "file.bin").read_bytes(), PAYLOAD)
        self.assertGreaterEqual(elapsed, 0.45)
        final_requests = [
            e for e in H.events
            if e[2] == "/file.bin" and e[1] in ("HEAD", "GET")
        ]
        self.assertEqual(len(final_requests), 1, final_requests)
        self.assertGreaterEqual(final_requests[0][0], started + 0.45)
        self.assertLessEqual(final_requests[0][0], finished)
        self.assertEqual(len([e for e in H.events if e[2] == "/file.bin"
                              and e[1] == "GET"]), 1)

    def test_probe_429_does_not_fan_out_to_fallback_requests(self):
        class H(_RateRangeHandler):
            pass

        H.reset(head_plan=[(429, {"Retry-After": "1"})])
        cfg = _cfg()
        with TestServer(H) as srv:
            with patch("core.probe.get_origin_rate_limiter",
                       return_value=_limiter()):
                ok, size, supports, _name, error, _h, _final = probe_with_headers(
                    srv.url, cfg, SessionManager(cfg)
                )
        self.assertFalse(ok)
        self.assertIn("429", error)
        self.assertEqual(H.head_count, 1)
        self.assertEqual(H.get_count, 0, "probe fell back after a 429")


if __name__ == "__main__":
    unittest.main()
