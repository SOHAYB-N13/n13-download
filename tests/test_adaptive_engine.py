"""Adaptive scheduler / server profile unit tests."""
from __future__ import annotations

import sys
import hashlib
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.adaptive_scheduler import MAX_SEGMENTS, plan_segments
from core.analyzer import Analysis
from core.control import TaskControl
from core.download import DownloadController
from core.optimizer import (
    AUTO_POLICY, CONSERVATIVE_POLICY, HIGH_PERFORMANCE_POLICY,
    HIGH_LATENCY_COLLAPSE_CONFIRM, HIGH_LATENCY_EVAL_FACTOR,
    HIGH_LATENCY_SETTLE_FACTOR, SmartOptimizer,
)
from core.parts import build_direct_parts, build_parts
from core.server_intelligence import (
    ServerProfileStore, get_server_profiles, origin_key, reset_server_profiles,
)
from core.session import SessionManager
from core.state import DownloadState
from core.throttle import BandwidthLimiter
from tests.helpers import RangeHandler, TestServer, test_config as _make_config


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class AdaptiveSchedulerTest(unittest.TestCase):
    def test_non_range_or_unknown_is_one(self):
        self.assertEqual(plan_segments(0, True, 1024 * 1024, 8, AUTO_POLICY, 0.01), 1)
        self.assertEqual(plan_segments(100 * 1024 * 1024, False, 1024 * 1024, 8, AUTO_POLICY, 0.01), 1)

    def test_large_low_latency_file_uses_fine_tiles_under_worker_ceiling(self):
        seg = plan_segments(32 * 1024 * 1024, True, 1024 * 1024, 8, AUTO_POLICY, 0.01)
        # 32 MiB / 1 MiB target = 32 ranges, capped by size/min_part and rounded
        # to whole waves of 8.
        self.assertEqual(seg, 32)
        self.assertEqual(seg % 8, 0)

    def test_high_latency_keeps_policy_target(self):
        low = plan_segments(32 * 1024 * 1024, True, 1024 * 1024, 8, AUTO_POLICY, 0.01)
        high = plan_segments(32 * 1024 * 1024, True, 1024 * 1024, 8, AUTO_POLICY, 0.20)
        self.assertEqual(high, 8)
        self.assertLess(high, low)

    def test_real_wan_latency_balances_request_overhead_and_tail_risk(self):
        from core.adaptive_scheduler import HIGH_LATENCY_S
        self.assertGreater(HIGH_LATENCY_S, 0.20)
        # A short transfer keeps 8 MiB tiles: its conservative ramp cannot use
        # extra queued ranges before the tail, so finer tiles only add RTTs.
        short = plan_segments(32 * 1024 * 1024, True, 2 * 1024 * 1024, 8, AUTO_POLICY, 0.6)
        self.assertEqual(short, 4)
        # A longer transfer keeps sixteen ranges for optimizer scheduling;
        # the physical direct layout replaces the final one with four pieces.
        wan = plan_segments(100 * 1024 * 1024, True, 2 * 1024 * 1024, 8, AUTO_POLICY, 0.6)
        lan = plan_segments(100 * 1024 * 1024, True, 2 * 1024 * 1024, 8, AUTO_POLICY, 0.04)
        self.assertEqual(wan, 16)
        self.assertGreater(lan, wan)

    def test_high_latency_tail_split_is_exact_and_reconstructable(self):
        from core.optimizer import SmartOptimizer
        total = 100 * 1024 * 1024 + 12347
        opt = SmartOptimizer(max_connections=8, clock=FakeClock())
        count, governor = opt.start(total, True, 2 * 1024 * 1024, latency_s=0.6)
        self.assertIsNotNone(governor)
        self.assertEqual(opt.tail_fanout, 4)
        first = build_direct_parts(
            total, count, Path("/tmp/plan.bin"), 64 * 1024,
            tail_fanout=opt.tail_fanout,
        )
        second = build_direct_parts(
            total, count, Path("/tmp/plan.bin"), 64 * 1024,
            tail_fanout=opt.tail_fanout,
        )
        self.assertEqual(len(first), count + opt.tail_fanout - 1)
        self.assertEqual(
            [(p.start, p.end) for p in first],
            [(p.start, p.end) for p in second],
        )
        self.assertEqual(first[0].start, 0)
        self.assertEqual(first[-1].end, total - 1)
        self.assertEqual(sum(p.size for p in first), total)
        for previous, current in zip(first, first[1:]):
            self.assertEqual(current.start, previous.end + 1)
        tail_sizes = [p.size for p in first[-opt.tail_fanout:]]
        self.assertLessEqual(max(tail_sizes) - min(tail_sizes), 1)
        self.assertLess(first[-1].size, first[0].size)

    def test_remainder_final_range_fanout_respects_actual_size(self):
        total = 64 * 1024 * 1024 + 12
        opt = SmartOptimizer(max_connections=8, clock=FakeClock())
        count, _governor = opt.start(
            total, True, 2 * 1024 * 1024, latency_s=0.6,
        )
        self.assertEqual(count, 16)
        self.assertEqual(opt.tail_fanout, 4)
        parts = build_direct_parts(
            total, count, Path("/tmp/plan.bin"), 64 * 1024,
            tail_fanout=opt.tail_fanout,
        )
        self.assertEqual(sum(part.size for part in parts), total)
        self.assertGreaterEqual(
            min(part.size for part in parts[-opt.tail_fanout:]),
            1024 * 1024,
        )

    def test_tail_split_is_disabled_with_one_allowed_connection(self):
        from core.optimizer import SmartOptimizer
        total = 100 * 1024 * 1024
        opt = SmartOptimizer(max_connections=1, clock=FakeClock())
        count, governor = opt.start(
            total, True, 2 * 1024 * 1024, latency_s=0.6,
        )
        self.assertEqual(governor.max_active, 1)
        self.assertEqual(opt.tail_fanout, 1)
        self.assertEqual(
            len(build_direct_parts(
                total, count, Path("/tmp/plan.bin"), 64 * 1024,
                tail_fanout=opt.tail_fanout,
            )),
            count,
        )

    def test_tail_split_is_disabled_when_adaptive_ramp_is_off(self):
        from core.optimizer import SmartOptimizer
        total = 100 * 1024 * 1024
        opt = SmartOptimizer(
            max_connections=8, adaptive=False, clock=FakeClock(),
        )
        count, governor = opt.start(
            total, True, 2 * 1024 * 1024, latency_s=0.6,
        )
        self.assertIsNone(governor)
        self.assertEqual(opt.tail_fanout, 1)
        self.assertEqual(
            len(build_direct_parts(
                total, count, Path("/tmp/plan.bin"), 64 * 1024,
                tail_fanout=opt.tail_fanout,
            )),
            count,
        )

    def test_small_file_keeps_policy_target(self):
        # 8 MiB is below the fine-tile threshold and stays at Auto's 4 MiB
        # target (2 ranges), avoiding unnecessary fragmentation on small files.
        self.assertEqual(plan_segments(8 * 1024 * 1024, True, 1024 * 1024, 8, AUTO_POLICY, 0.01), 2)

    def test_large_file_request_fanout_is_bounded(self):
        seg = plan_segments(8 * 1024 * 1024 * 1024, True, 1024 * 1024, 8, HIGH_PERFORMANCE_POLICY, 0.01)
        self.assertLessEqual(seg, MAX_SEGMENTS)
        self.assertGreater(seg, 8)

    def test_conservative_keeps_larger_ranges(self):
        auto = plan_segments(32 * 1024 * 1024, True, 1024 * 1024, 8, AUTO_POLICY, 0.01)
        cons = plan_segments(32 * 1024 * 1024, True, 1024 * 1024, 3, CONSERVATIVE_POLICY, 0.01)
        self.assertLessEqual(cons, auto)

    def test_ranges_respect_min_part_floor(self):
        seg = plan_segments(32 * 1024 * 1024, True, 4 * 1024 * 1024, 8, AUTO_POLICY, 0.01)
        self.assertLessEqual(seg, 8)

    def test_planned_ranges_tile_file_exactly_across_sizes_and_modes(self):
        sizes = [
            3 * 1024 * 1024,
            32 * 1024 * 1024 + 777,
            100 * 1024 * 1024 + 12345,
            512 * 1024 * 1024 + 99,
        ]
        policies = [
            AUTO_POLICY, HIGH_PERFORMANCE_POLICY,
            CONSERVATIVE_POLICY,
        ]
        for policy in policies:
            for latency in (0.01, 0.6):
                for size in sizes:
                    n = plan_segments(size, True, 2 * 1024 * 1024, 8,
                                      policy, latency)
                    self.assertGreaterEqual(n, 1)
                    self.assertLessEqual(n, MAX_SEGMENTS)
                    parts = build_parts(
                        size, n, Path("/tmp/plan.bin"), 64 * 1024
                    )
                    self.assertEqual(len(parts), n)
                    covered = 0
                    for part in sorted(parts, key=lambda p: p.start):
                        self.assertEqual(part.start, covered)
                        self.assertGreaterEqual(part.end, part.start)
                        self.assertGreater(part.end - part.start + 1, 0)
                        covered = part.end + 1
                    self.assertEqual(covered, size, "gap/overlap in planned ranges")
                    self.assertEqual(sum(p.size for p in parts), size)

    def test_segment_count_is_bounded_for_huge_file(self):
        n = plan_segments(
            64 * 1024 * 1024 * 1024, True, 2 * 1024 * 1024, 8,
            AUTO_POLICY, 0.01,
        )
        self.assertLessEqual(n, MAX_SEGMENTS)
        self.assertGreater(n, 8)


class TailLayoutResumeTest(unittest.TestCase):
    def test_same_count_different_layout_remaps_and_verifies_whole_file(self):
        import tests.helpers as helpers

        original_data = helpers.DATA
        data = bytes(range(256)) * (256 * 1024)
        helpers.DATA = data
        out = Path(tempfile.mkdtemp(prefix="n13-tail-resume-"))
        try:
            total = len(data)
            file_path = out / "file.bin"
            file_path.write_bytes(data)
            # Eleven uniform old ranges have the same physical count as the
            # desired eight-base-range + four-tail-piece layout, but different
            # boundaries.  Half of each old range is proven on disk.
            old_parts = build_direct_parts(
                total, 11, file_path, 64 * 1024, tail_fanout=1,
            )
            for part in old_parts:
                part.written = part.size // 2
            state = DownloadState(file_path.with_suffix(".bin.dlstate"))
            state.save(
                "http://placeholder/file.bin", total, old_parts, len(old_parts),
                etag='"abc123"', layout="direct",
            )
            cfg = _make_config(connection_mode="auto", smart_max_connections=8)
            prints = []
            with TestServer(RangeHandler) as srv:
                state.save(
                    srv.url, total, old_parts, len(old_parts),
                    etag='"abc123"', layout="direct",
                )
                analysis = Analysis(
                    ok=True, url=srv.url, probed_at=time.time(),
                    final_url=srv.url, total_size=total, supports_range=True,
                    filename="file.bin", etag='"abc123"', probe_seconds=0.6,
                )
                controller = DownloadController(
                    cfg, SessionManager(cfg),
                    console_print=lambda *args, **kwargs: prints.append(
                        " ".join(str(arg) for arg in args)
                    ),
                    show_progress=False,
                )
                expected = hashlib.sha256(data).hexdigest()
                ok = controller.download_file(
                    srv.url, out, pre_analysis=analysis,
                    verify_checksum=True, expected_hash=expected,
                )
            self.assertTrue(ok, getattr(controller, "last_error", ""))
            self.assertEqual(hashlib.sha256(file_path.read_bytes()).hexdigest(), expected)
            self.assertTrue(any("Range layout/thread count changed" in p for p in prints))
            segments = controller.last_report.segments
            self.assertEqual(len(segments), 11)
            self.assertEqual(segments[0].start, 0)
            self.assertEqual(segments[-1].end, total - 1)
            self.assertEqual(sum(s.expected for s in segments), total)
            for previous, current in zip(segments, segments[1:]):
                self.assertEqual(current.start, previous.end + 1)
            self.assertLess(segments[-1].expected, segments[0].expected)
        finally:
            helpers.DATA = original_data
            shutil.rmtree(out, ignore_errors=True)


class OptimizerEnhancedTest(unittest.TestCase):
    def test_legacy_start_keeps_old_plan_contract(self):
        opt = SmartOptimizer(max_connections=8, clock=FakeClock())
        seg, gov = opt.start(4096 * 1024 * 1024, True)
        self.assertEqual(seg, 16)
        self.assertIsNotNone(gov)

    def test_latency_aware_start_uses_adaptive_plan(self):
        opt = SmartOptimizer(max_connections=8, clock=FakeClock())
        seg, gov = opt.start(32 * 1024 * 1024, True, 1024 * 1024, latency_s=0.01)
        self.assertEqual(seg, 32)
        self.assertEqual(gov.max_active, 8)

    def test_preferred_connections_seed_only_starting_level(self):
        opt = SmartOptimizer(max_connections=8, clock=FakeClock())
        opt.set_preferred_connections(3)
        seg, gov = opt.start(32 * 1024 * 1024, True, 1024 * 1024, latency_s=0.01)
        self.assertEqual(seg, 32)
        self.assertEqual(gov.max_active, 3)
        self.assertEqual(opt.connection_limit, 8)
        self.assertFalse(opt.fair_share_capped)

    def test_error_wave_is_debounced(self):
        clock = FakeClock()
        opt = SmartOptimizer(max_connections=8, clock=clock)
        opt.start(32 * 1024 * 1024, True, 1024 * 1024, latency_s=0.01)
        opt.on_server_error(503)
        self.assertEqual(opt.final_connections, 4)
        opt.on_server_error(503)          # same instant wave: no second halving
        self.assertEqual(opt.final_connections, 4)
        self.assertEqual(opt.adverse_events, 1)
        clock.advance(1.0)                # after debounce window, a new wave may halve
        opt.on_server_error(503)
        self.assertEqual(opt.final_connections, 2)
        self.assertEqual(opt.adverse_events, 2)

    def test_429_wave_allows_one_extra_reduction_then_stops(self):
        clock = FakeClock()
        opt = SmartOptimizer(max_connections=8, clock=clock)
        opt.start(32 * 1024 * 1024, True, 1024 * 1024, latency_s=0.01)
        opt.on_server_error(429)          # 8 -> 4
        opt.on_server_error(429)          # same wave: one extra 4 -> 2 allowed
        opt.on_server_error(429)          # further 429s in the wave must not halve to 1
        self.assertEqual(opt.final_connections, 2)
        self.assertEqual(opt.adverse_events, 2)
        clock.advance(1.0)
        opt.on_server_error(429)          # a later wave may reduce further
        self.assertEqual(opt.final_connections, 1)

    def test_fair_share_cap_does_not_mark_server_adverse(self):
        opt = SmartOptimizer(max_connections=8, clock=FakeClock())
        opt.set_fair_ceiling(4)
        self.assertTrue(opt.fair_share_capped)
        opt.start(32 * 1024 * 1024, True, 1024 * 1024, latency_s=0.01)
        self.assertEqual(opt.final_connections, 4)
        self.assertEqual(opt.adverse_events, 0)

    def test_high_latency_start_is_conservative_but_local_stays_full(self):
        from core.optimizer import HIGH_LATENCY_START_CONNECTIONS
        self.assertEqual(HIGH_LATENCY_START_CONNECTIONS, 4)
        wan = SmartOptimizer(max_connections=8, clock=FakeClock())
        seg, gov = wan.start(100 * 1024 * 1024, True, 2 * 1024 * 1024, latency_s=0.6)
        self.assertTrue(wan.high_latency_mode)
        self.assertEqual(gov.max_active, 4)
        self.assertLess(gov.max_active, wan.ceiling)
        lan = SmartOptimizer(max_connections=8, clock=FakeClock())
        _, gov_lan = lan.start(100 * 1024 * 1024, True, 2 * 1024 * 1024, latency_s=0.02)
        self.assertFalse(lan.high_latency_mode)
        self.assertEqual(gov_lan.max_active, 8)

    def test_failed_growth_probe_reverts_and_stops_probing_upward(self):
        clock = FakeClock()
        opt = SmartOptimizer(max_connections=8, clock=clock, log=lambda *a, **k: None)
        opt.set_preferred_connections(4)
        opt.start(100 * 1024 * 1024, True, 2 * 1024 * 1024, latency_s=0.02)
        self.assertEqual(opt.final_connections, 4)
        clock.advance(2.0)
        completed = 8 * 1024 * 1024
        opt.observe(completed, 100 * 1024 * 1024)  # primes the eval clock
        clock.advance(1.0)
        completed += 2 * 1024 * 1024
        opt.observe(completed, 100 * 1024 * 1024)  # warmup passed -> grows to 5
        self.assertEqual(opt.final_connections, 5)
        opt.on_server_error(429)                   # growth probe rejected
        self.assertEqual(opt.final_connections, 4)
        self.assertEqual(opt.adverse_events, 1)
        clock.advance(16.0)
        completed += 32 * 1024 * 1024   # keep normal throughput after cooldown
        opt.observe(completed, 100 * 1024 * 1024)
        self.assertEqual(opt.final_connections, 4,
                         "failed growth probe must keep the safe concurrency")

    def test_global_pause_only_for_unadvised_429(self):
        clock = FakeClock()
        opt = SmartOptimizer(max_connections=8, clock=clock, log=lambda *a, **k: None)
        opt.start(100 * 1024 * 1024, True, 2 * 1024 * 1024, latency_s=0.02)
        opt.on_server_error(500)
        self.assertEqual(opt.server_pause_remaining(), 0.0)
        clock.advance(1.0)
        opt.on_server_error(503)
        self.assertEqual(opt.server_pause_remaining(), 0.0)
        clock.advance(1.0)
        opt.on_server_error(429, retry_after=1.0)
        self.assertEqual(opt.server_pause_remaining(), 0.0)
        clock.advance(1.0)
        opt.on_server_error(429)
        self.assertGreater(opt.server_pause_remaining(), 0.0)
        self.assertLessEqual(opt.server_pause_remaining(), 5.0)

    def test_growth_probe_is_not_judged_before_settle_window(self):
        clock = FakeClock()
        opt = SmartOptimizer(max_connections=8, clock=clock,
                             log=lambda *a, **k: None)
        opt.set_preferred_connections(4)
        opt.start(100 * 1024 * 1024, True, 2 * 1024 * 1024, latency_s=0.01)
        self.assertEqual(opt.final_connections, 4)
        clock.advance(2.0)
        completed = 8 * 1024 * 1024
        opt.observe(completed, 100 * 1024 * 1024)  # prime eval clock
        clock.advance(1.0)
        completed += 4 * 1024 * 1024
        opt.observe(completed, 100 * 1024 * 1024)  # grow 4 -> 5, probing
        self.assertEqual(opt.final_connections, 5)
        self.assertTrue(opt._probing)
        # 1.0 s is less than AUTO settle=1.5: the probe must not be judged yet.
        clock.advance(1.0)
        completed += 4 * 1024 * 1024
        opt.observe(completed, 100 * 1024 * 1024)
        self.assertEqual(opt.final_connections, 5)
        self.assertTrue(opt._probing, "probe judged before its settle window")
        clock.advance(0.6)  # now past settle
        completed += 2 * 1024 * 1024
        opt.observe(completed, 100 * 1024 * 1024)
        self.assertFalse(opt._probing, "probe never evaluated after settle")

    def test_high_latency_damps_noisy_eval_and_collapse_windows(self):
        self.assertGreaterEqual(HIGH_LATENCY_EVAL_FACTOR, 2.0)
        self.assertGreaterEqual(HIGH_LATENCY_SETTLE_FACTOR, 2.0)
        self.assertGreaterEqual(HIGH_LATENCY_COLLAPSE_CONFIRM, 2)
        clock = FakeClock()
        opt = SmartOptimizer(max_connections=4, clock=clock,
                             log=lambda *a, **k: None)
        opt.start(100 * 1024 * 1024, True, 2 * 1024 * 1024, latency_s=0.6)
        self.assertTrue(opt.high_latency_mode)
        self.assertEqual(opt.final_connections, 4)
        clock.advance(2.0)
        completed = 10 * 1024 * 1024
        opt.observe(completed, 100 * 1024 * 1024)  # prime eval clock
        # High-latency eval interval is 2 s; a 1.0 s sample is ignored.
        clock.advance(1.0)
        completed += 10 * 1024 * 1024
        opt.observe(completed, 100 * 1024 * 1024)
        self.assertEqual(opt._best_rate, 0.0)
        clock.advance(1.0)
        completed += 20 * 1024 * 1024   # 10 MiB/s over the 2 s window
        opt.observe(completed, 100 * 1024 * 1024)
        self.assertGreater(opt._best_rate, 0.0)
        # One collapsed window must not halve a high-latency plan.
        clock.advance(2.0)
        completed += 100 * 1024          # tiny progress -> collapsed
        opt.observe(completed, 100 * 1024 * 1024)
        self.assertEqual(opt.final_connections, 4)
        self.assertEqual(opt._low_window_streak, 1)
        clock.advance(2.0)
        completed += 100 * 1024          # second confirmed collapse window
        opt.observe(completed, 100 * 1024 * 1024)
        self.assertEqual(opt.final_connections, 3)
        self.assertEqual(opt._low_window_streak, 0)


class ServerProfileTest(unittest.TestCase):
    def test_origin_key_normalizes_default_ports(self):
        self.assertEqual(origin_key("https://Example.COM/a?b=1"), "https://example.com:443")
        self.assertEqual(origin_key("http://example.com:8080/x"), "http://example.com:8080")
        self.assertEqual(origin_key("not a url"), origin_key("not a url"))

    def test_adverse_reduction_teaches_safe_connections_until_expiry(self):
        clock = FakeClock()
        store = ServerProfileStore(ttl=100.0, clock=clock)
        key = "http://example.test:80"
        self.assertEqual(store.suggest_connections(key, 8), 8)
        prof = store.record(key, ok=True, connections=4, ceiling=8,
                            adverse=True)
        self.assertEqual(prof.safe_connections, 4)
        self.assertEqual(store.suggest_connections(key, 8), 4)
        clock.advance(101.0)
        self.assertIsNone(store.get(key))
        self.assertEqual(store.suggest_connections(key, 8), 8)

    def test_fair_share_cap_is_not_recorded_as_server_limit(self):
        clock = FakeClock()
        store = ServerProfileStore(ttl=100.0, clock=clock)
        key = "http://fair.test:80"
        store.record(key, ok=True, connections=2, ceiling=8, adverse=True,
                     fair_share_capped=True)
        self.assertEqual(store.suggest_connections(key, 8), 8)

    def test_clean_successes_raise_learned_hint_slowly(self):
        clock = FakeClock()
        store = ServerProfileStore(ttl=100.0, clock=clock)
        key = "http://grow.test:80"
        store.record(key, ok=True, connections=4, ceiling=8, adverse=True)
        self.assertEqual(store.suggest_connections(key, 8), 4)
        for i in range(3):
            store.record(key, ok=True, connections=4, ceiling=8, adverse=False)
        self.assertEqual(store.suggest_connections(key, 8), 5)

    def test_profile_eviction_is_bounded(self):
        store = ServerProfileStore(ttl=1000.0, max_entries=2, clock=FakeClock())
        for i in range(4):
            store.record(f"http://h{i}:80", ok=True, connections=4, ceiling=8,
                         adverse=True)
        store.record("http://fresh:80", ok=True, connections=4, ceiling=8, adverse=False)
        # At most two entries survive; the most recent one is retained.
        self.assertIsNotNone(store.get("http://fresh:80"))


class ThrottleConcurrencyTest(unittest.TestCase):
    def test_concurrent_consume_reserves_slots_instead_of_leaking_rate(self):
        limiter = BandwidthLimiter(1024 * 1024)  # 1 MiB/s
        limiter._tokens = 0.0
        limiter._burst = 0.0                     # force all consumers into debt
        chunk = 64 * 1024                        # 64 KiB each, 4 threads
        start = time.monotonic()
        done = []

        def worker():
            limiter.consume(chunk)
            done.append(True)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(3)
        elapsed = time.monotonic() - start
        self.assertEqual(len(done), 4)
        # 4 x 64 KiB at 1 MiB/s must take ~0.25 s; the old bucket woke every
        # thread after its own 64 ms sleep (~0.07 s) and multiplied the rate.
        self.assertGreaterEqual(elapsed, 0.16)
        self.assertLess(elapsed, 1.5)


class ProfileIntegrationTest(unittest.TestCase):
    def test_learned_safe_connections_seed_the_next_download(self):
        reset_server_profiles()
        out = Path(tempfile.mkdtemp(prefix="n13-prof-"))
        try:
            with TestServer(RangeHandler) as srv:
                key = origin_key(srv.url)
                get_server_profiles().record(
                    key, ok=True, connections=1, ceiling=8, adverse=True,
                )
                cfg = _make_config(connection_mode="auto", smart_max_connections=8)
                logged = []
                events = []
                ctrl = DownloadController(
                    cfg, SessionManager(cfg), show_progress=False,
                    console_print=lambda *a, **k: logged.append(
                        " ".join(str(x) for x in a)
                    ),
                )
                ok = ctrl.download_file(
                    srv.url, out, control=TaskControl(),
                    smart_callback=events.append,
                )
                self.assertTrue(ok)
                self.assertTrue(any("Server profile: starting with 1" in line
                                    for line in logged), logged)
                self.assertEqual(events[0], "1")
                self.assertTrue((out / "file.bin").exists())
        finally:
            reset_server_profiles()
            shutil.rmtree(out, ignore_errors=True)

    def test_adverse_download_updates_the_profile(self):
        reset_server_profiles()
        store = get_server_profiles()
        out = Path(tempfile.mkdtemp(prefix="n13-prof2-"))
        try:
            with TestServer(RangeHandler) as srv:
                key = origin_key(srv.url)
                cfg = _make_config(connection_mode="auto", smart_max_connections=8)
                ctrl = DownloadController(cfg, SessionManager(cfg), show_progress=False)
                self.assertTrue(ctrl.download_file(srv.url, out, control=TaskControl()))
                prof = store.get(key)
                self.assertIsNotNone(prof)
                self.assertGreaterEqual(prof.samples, 1)
                # A clean ranged download should not invent a lower safe cap.
                self.assertEqual(prof.safe_connections, 0)
                self.assertEqual(prof.adverse_events, 0)
        finally:
            reset_server_profiles()
            shutil.rmtree(out, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
