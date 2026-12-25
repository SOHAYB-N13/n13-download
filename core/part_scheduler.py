"""Dynamic direct-layout part scheduling, tail work-stealing and watchdog.

The adaptive planner creates enough ranges for all allowed connections, but a
fixed range plan still has two failure modes on a real network:

* one connection (or one CDN edge slot) is much slower than its peers, and
  with a finite queue it ends up owning the final stretch of the file alone;
* a connection goes silent mid-range and holds the tail until the long socket
  timeout expires.

This coordinator keeps the exact byte-range/accounting invariants of
``DownloadPart`` while letting an idle worker split the unwritten remainder of
an active direct range: a healthy donor keeps the lower half on its existing
response while the helper takes the upper half; a stalled donor is taken over
at its flushed frontier and its dead socket aborted.  A watchdog observes live
attempts and aborts stalled or far-too-slow sockets so the existing retry path
can resume from the exact offset on disk.  All operations are byte-exact; no
range is ever owned by two writers at the same offset (the frontier and range
end are mutated and serialised under the part lock).
"""

from __future__ import annotations

import collections
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional, Tuple

from core.parts import DownloadPart


def _sock_shutdown(response) -> bool:
    """Unblock a streamed response stuck in a socket read.

    Only shuts the socket down; the owning reader thread closes the response
    and releases its connection.  Closing a requests/urllib3 response from a
    second thread races the reader (observed as invalid-fd / NoneType errors),
    so it is used only as a fallback when no socket can be found.
    """
    try:
        from core.download import _response_socket

        sock = _response_socket(response)
        if sock is not None:
            try:
                sock.shutdown(2)  # SHUT_RDWR
            except OSError:
                pass
            if sys.platform == "win32":
                # Winsock shutdown() from another thread does not wake a
                # thread already blocked in synchronous recv(); closing the
                # socket does.  The owning reader handles the resulting error
                # through its normal retry path.
                try:
                    sock.close()
                except OSError:
                    pass
            return True
    except Exception:
        pass
    return False


@dataclass
class LiveAttempt:
    """One active network attempt for a direct range."""

    part: DownloadPart
    response: object
    token: int
    started_at: float
    last_byte_at: float
    first_byte_at: Optional[float] = None
    bytes: int = 0
    samples: Deque[Tuple[float, int]] = field(default_factory=collections.deque)
    abort_reason: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def note_progress(self, byte_count: int, now: Optional[float] = None) -> None:
        if byte_count <= 0:
            return
        t = time.monotonic() if now is None else now
        with self._lock:
            if self.abort_reason:
                return
            self.bytes += byte_count
            self.last_byte_at = t
            if self.first_byte_at is None:
                self.first_byte_at = t
            # Liveness updates every fragment; speed samples are bounded to
            # ~20 Hz so tiny socket reads do not grow the deque or burn CPU.
            if not self.samples or t - self.samples[-1][0] >= 0.05:
                self.samples.append((t, self.bytes))
                cutoff = t - 6.0
                while len(self.samples) > 2 and self.samples[0][0] < cutoff:
                    self.samples.popleft()

    def mark_started(self, now: Optional[float] = None) -> None:
        t = time.monotonic() if now is None else now
        with self._lock:
            self.started_at = t
            self.last_byte_at = t

    def recent_speed(self, now: float, window: float = 2.0) -> float:
        with self._lock:
            if not self.samples:
                return 0.0
            last_t, last_b = self.samples[-1]
            if now - last_t > 2.0:
                return 0.0
            old_t, old_b = last_t, last_b
            for t, b in self.samples:
                if last_t - t <= window:
                    old_t, old_b = t, b
                    break
            dt = last_t - old_t
            if dt < 0.25:
                life = max(0.05, now - self.started_at)
                return last_b / life
            return max(0.0, (last_b - old_b) / dt)

    def lifetime_speed(self, now: float) -> float:
        with self._lock:
            if self.bytes <= 0:
                return 0.0
            dt = max(0.05, now - self.started_at)
            return self.bytes / dt

    def snapshot(self) -> Tuple[int, float, float, float]:
        with self._lock:
            return (
                self.bytes,
                self.started_at,
                self.last_byte_at,
                self.first_byte_at or 0.0,
            )

    def abort(self, reason: str) -> bool:
        """Mark the attempt aborted and unblock its socket.  Idempotent."""
        with self._lock:
            if self.abort_reason:
                return False
            self.abort_reason = reason
            response = self.response
        if not _sock_shutdown(response):
            try:
                response.close()
            except Exception:
                pass
        return True


class PartCoordinator:
    """Thread-safe queue/active set over one download's direct layout parts."""

    def __init__(self, parts: List[DownloadPart], split_floor: int) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self.parts: List[DownloadPart] = parts  # mutated in place, sorted by start
        self._queue: Deque[DownloadPart] = collections.deque(
            sorted((p for p in parts if not p.is_complete), key=lambda p: p.start)
        )
        self._active: Dict[int, LiveAttempt] = {}
        self._attempt_seq = 0
        self._next_index = max((p.index for p in parts), default=-1) + 1
        self.split_floor = max(64 * 1024, int(split_floor))
        # Bound dynamic fragmentation: enough room for genuine tail splits
        # without letting a pathological loop create thousands of tiny
        # requests for one file.
        self.max_parts = min(2048, max(len(parts) + 16, len(parts) * 4))
        self._stop = threading.Event()
        self.best_link_rate = 0.0
        self._link_since: Optional[float] = None
        self._link_bytes = 0
        self._shed_times: Dict[int, List[float]] = collections.defaultdict(list)
        self.total_splits = 0

    # ------------------------------------------------------------------ #
    # Queue / active lifecycle
    # ------------------------------------------------------------------ #

    def next_part(self) -> Optional[DownloadPart]:
        with self._lock:
            while self._queue:
                part = self._queue.popleft()
                if part.is_complete:
                    continue
                return part
            return None

    def begin_attempt(self, part: DownloadPart, response) -> LiveAttempt:
        now = time.monotonic()
        with self._lock:
            self._attempt_seq += 1
            attempt = LiveAttempt(
                part=part, response=response, token=self._attempt_seq,
                started_at=now, last_byte_at=now,
            )
            self._active[id(part)] = attempt
            self._cond.notify_all()
            return attempt

    def end_attempt(self, attempt: LiveAttempt) -> None:
        with self._lock:
            current = self._active.get(id(attempt.part))
            if current is attempt:
                self._active.pop(id(attempt.part), None)
            self._cond.notify_all()

    def active_attempts(self) -> List[LiveAttempt]:
        with self._lock:
            return list(self._active.values())

    def abort_all(self, reason: str = "cancel") -> int:
        """Unblock every active response (used when the task is cancelled)."""
        with self._lock:
            attempts = list(self._active.values())
        count = 0
        for attempt in attempts:
            if attempt.abort(reason):
                count += 1
        with self._cond:
            self._cond.notify_all()
        return count

    def total_written(self) -> int:
        with self._lock:
            return sum(p.downloaded_size for p in self.parts)

    def has_pending_work(self) -> bool:
        with self._lock:
            if any(not p.is_complete for p in self._queue):
                return True
            return any(not a.part.is_complete for a in self._active.values())

    def wait_for_change(self, timeout: float = 0.05) -> None:
        """Sleep until an attempt/queue change or timeout (no busy 0.05 loop)."""
        with self._cond:
            self._cond.wait(timeout=timeout)

    def snapshot(self) -> List[DownloadPart]:
        """Stable copies of the current range plan for state persistence."""
        with self._lock:
            out: List[DownloadPart] = []
            for p in self.parts:
                with p.lock:
                    start, end = p.start, p.end
                    written = min(max(0, p.written), max(0, end - start + 1))
                    done = p.done or written >= (end - start + 1)
                    out.append(DownloadPart(
                        index=p.index, start=start, end=end, path=p.path,
                        done=done, shared=p.shared, written=written,
                    ))
            return out

    # ------------------------------------------------------------------ #
    # Tail work stealing
    # ------------------------------------------------------------------ #

    def try_steal(self, now: Optional[float] = None,
                  min_remaining: Optional[int] = None,
                  min_eta_s: float = 0.0) -> Optional[DownloadPart]:
        """Give an idle worker part of an active range's unwritten remainder.

        A quiet/stalled donor is taken over at its flushed frontier (the donor
        part completes and its socket is aborted).  A healthy lagging donor is
        split in half: the donor keeps the lower half on its existing response
        and the returned new ``DownloadPart`` covers the upper half.  Every
        split preserves exact contiguous byte tiling.
        """
        t = time.monotonic() if now is None else now
        floor = self.split_floor if min_remaining is None else max(
            self.split_floor, int(min_remaining)
        )
        victim: Optional[LiveAttempt] = None
        new_part: Optional[DownloadPart] = None
        stalled_takeover = False
        with self._lock:
            if len(self.parts) >= self.max_parts:
                return None
            # (priority, remaining, eta, stalled, attempt)
            candidates: List[Tuple[int, int, float, bool, LiveAttempt]] = []
            for attempt in self._active.values():
                part = attempt.part
                if not part.shared or part.is_complete:
                    continue
                with part.lock:
                    remaining = part.size - min(max(0, part.written), part.size)
                    written = part.written
                if written <= 0 or remaining < floor:
                    continue
                _bytes, started, last_byte, _first = attempt.snapshot()
                quiet = t - last_byte
                stalled = (quiet >= 1.5) or (started > 0 and t - started >= 2.0 and _bytes <= 0)
                if stalled:
                    # Stalled/quiet donor: take over the entire unwritten
                    # suffix at its flushed frontier so the dead socket stops
                    # holding it, and abort the donor's response.
                    candidates.append((2, remaining, 0.0, True, attempt))
                    continue
                if remaining < 2 * floor:
                    continue
                speed = attempt.recent_speed(t)
                if speed <= 0.0:
                    speed = attempt.lifetime_speed(t)
                eta = remaining / max(speed, 1.0)
                if min_eta_s > 0.0 and eta < min_eta_s:
                    continue
                candidates.append((1, remaining, eta, False, attempt))
            if not candidates:
                return None
            # Prefer rescuing a stalled tail, then the range with the most
            # bytes left; ties go to the slower estimated finish time.
            candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
            for _prio, _remaining, _eta, stalled, cand in candidates:
                part = cand.part
                if stalled:
                    split = part.try_split_tail(floor)
                else:
                    # Healthy lagging range: take only the upper half so the
                    # donor keeps transferring its lower half (no socket reset,
                    # no wasted in-flight bytes, logarithmic fragment growth).
                    split = part.try_split_middle(floor)
                if split is None:
                    continue
                cut, old_end = split
                new_part = DownloadPart(
                    index=self._next_index, start=cut, end=old_end,
                    path=part.path, shared=True,
                )
                self._next_index += 1
                self.parts.append(new_part)
                self.parts.sort(key=lambda p: p.start)
                self.total_splits += 1
                victim = cand
                stalled_takeover = stalled
                break
            if new_part is None or victim is None:
                return None
            if stalled_takeover:
                # Only an unresponsive donor is aborted; healthy split stays
                # undisturbed on its existing response.
                victim.abort("stolen")
            self._cond.notify_all()
            return new_part

    # ------------------------------------------------------------------ #
    # Monitor
    # ------------------------------------------------------------------ #

    def monitor_tick(
        self,
        *,
        now: Optional[float] = None,
        stall_abort_s: float = 4.0,
        probe_latency_s: float = 0.0,
        disk_slow_until: float = 0.0,
        shed_enabled: bool = True,
        max_sheds_per_part: int = 4,
        shed_cooldown_s: float = 20.0,
        slow_min_age_s: float = 2.5,
        abort_silent_single: bool = False,
    ) -> Dict[str, int]:
        """Detect stalled / far-too-slow connections and abort them.

        Returns counts of aborted attempts by reason (``stall`` / ``slow``) so
        the controller can record diagnostics.  A range is never aborted while
        the disk is known to be holding writes, and slow shedding only acts
        when another peer is clearly faster.
        """
        t = time.monotonic() if now is None else now
        counts = {"stall": 0, "slow": 0}
        with self._lock:
            attempts = [
                a for a in self._active.values()
                if not a.part.is_complete
            ]
            if not attempts:
                return counts
            # Snapshot every active attempt once per tick.  The watchdog used
            # to re-lock every peer O(n^2) times and scan all parts for the
            # aggregate link rate even on ticks <1 s apart.
            attempt_snapshots = {id(a): a.snapshot() for a in attempts}
            recent_speeds = {}
            for a in attempts:
                speed_now = a.recent_speed(t)
                if speed_now <= 0.0:
                    speed_now = a.lifetime_speed(t)
                recent_speeds[id(a)] = max(0.0, speed_now)
            # Update the aggregate link-rate window (1 second), mirroring the
            # measured ability of the whole transfer, not one socket.
            if self._link_since is None:
                self._link_since = t
                self._link_bytes = sum(p.downloaded_size for p in self.parts)
            elif t - self._link_since >= 1.0:
                total = sum(p.downloaded_size for p in self.parts)
                dt = t - self._link_since
                rate = max(0.0, (total - self._link_bytes) / dt)
                if disk_slow_until <= t:
                    self.best_link_rate = max(self.best_link_rate, rate)
                self._link_since = t
                self._link_bytes = total

            disk_busy = disk_slow_until > t
            now_peers: List[LiveAttempt] = list(attempts)
            for attempt in list(attempts):
                part = attempt.part
                bytes_n, started, last_byte, first_byte = attempt_snapshots[id(attempt)]
                quiet = t - last_byte
                # ---- Stall: no body byte for too long ------------------
                # Body progress is recorded per read fragment, so a silent
                # connection reaches the stall threshold regardless of its
                # steady pace; slow (but alive) connections keep refreshing it.
                if quiet >= stall_abort_s and not disk_busy:
                    peers_receiving = any(
                        other is not attempt
                        and (t - attempt_snapshots[id(other)][2]) <= 1.5
                        for other in now_peers
                    )
                    if (
                        peers_receiving
                        or (len(now_peers) == 1 and bytes_n > 0)
                        or abort_silent_single
                    ):
                        if attempt.abort("stall"):
                            counts["stall"] += 1
                        continue
                # ---- Slow connection shed -----------------------------
                if not shed_enabled or disk_busy or len(now_peers) < 2:
                    continue
                if bytes_n <= 0 or started <= 0.0:
                    continue
                # A socket that is slow while all peers are silent too is not
                # evidence of one bad path (could be a line-wide stall).
                if not any(
                    other is not attempt
                    and (t - attempt_snapshots[id(other)][2]) <= 1.5
                    for other in now_peers
                ):
                    continue
                # Only peers that are still receiving in the last 1.5s
                # participate.  Compare against their *current recent* speed,
                # not a historical/lifetime average: when the whole link dips
                # every peer slows together, so no socket is an outlier and
                # shedding all of them just forces a reconnect wave.
                peer_recent = []
                for other in now_peers:
                    if other is attempt:
                        continue
                    if (t - attempt_snapshots[id(other)][2]) > 1.5:
                        continue
                    peer_speed = recent_speeds[id(other)]
                    if peer_speed > 0.0:
                        peer_recent.append(peer_speed)
                if not peer_recent:
                    continue
                on_net = t - started
                if on_net < max(0.0, float(slow_min_age_s)):
                    continue
                speed = recent_speeds[id(attempt)]
                if speed <= 0.0:
                    continue
                one = max(peer_recent)
                link = max(self.best_link_rate, speed)
                receiving = max(1, len(now_peers))
                bar = min(one, max(link, one) / receiving)
                if bar <= 0:
                    continue
                with part.lock:
                    remaining = max(0, part.size - min(part.written, part.size))
                eta = remaining / max(speed, 1.0)
                # Only shed when far slower (1/8) than what a peer sustains
                # and at least ~3s of work would remain at its pace.  The wide
                # ratio leaves normal WAN variance / TCP slow start alone
                # while still replacing a genuinely stuck socket.
                if speed * 8.0 >= bar or eta <= 3.0:
                    continue
                hist = self._shed_times.setdefault(id(part), [])
                hist[:] = [when for when in hist if t - when <= shed_cooldown_s]
                if len(hist) >= max_sheds_per_part:
                    continue
                hist.append(t)
                if attempt.abort("slow"):
                    counts["slow"] += 1
        return counts

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()


def build_split_floor(min_part_size: int, explicit_min_part_size: int) -> int:
    """Minimum remainder that may be carved off as a stolen suffix.

    The shipped 2 MiB default already enables a 1 MiB adaptive tile floor, so
    a 128 KiB tail-steal floor lets idle workers help even a slow 1 MiB range;
    the coordinator's estimated-finish-time guard stops splitting once the
    remaining time is too short to pay for another request.  An explicit
    non-default minimum is respected.
    """
    try:
        configured = int(explicit_min_part_size or 0)
    except (TypeError, ValueError):
        configured = 0
    if configured and configured != 2 * 1024 * 1024:
        return max(256 * 1024, configured)
    return max(64 * 1024, min(int(min_part_size or 0), 128 * 1024))
