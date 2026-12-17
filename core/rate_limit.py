"""Process-wide HTTP origin rate-limit coordination.

Why this exists
===============
A throttled origin answers HTTP 429.  Letting each worker (and each concurrent
download against the same origin) interpret that independently produces the same
failure we measured on a real server: every worker keeps issuing a request,
receives its own 429, backs off on a private schedule, and the origin sees a
retry storm instead of one client respecting the cooldown.

This module keeps one small, bounded, expiring record per normalised origin
(``scheme://host:port``).  All workers and all downloads in the process share
it.  When a 429 is observed:

* ``Retry-After`` is parsed (delta-seconds or HTTP-date) and clamped to a sane
  maximum; a missing/malformed header falls back to a short default cooldown.
* A later 429 can only extend the cooldown, never shorten it.
* Workers wait on a condition (no busy spin) while the cooldown is active, and
  the wait is cancel-aware in the caller.
* After the cooldown expires, a short recovery window staggers new probes with
  a per-origin spacing so every queued worker does not wake and stampede the
  origin at the same instant.
* The record expires after the recovery window and the store is bounded, so
  stale state cannot poison an origin forever and memory cannot grow without
  bound.  Nothing is persisted to disk and no URLs/headers are stored in logs.

The limiter is clock-injectable so deterministic tests need no sleeping.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Optional

import requests

from core.server_intelligence import origin_key

#: Default cooldown for an unadvised HTTP 429 (seconds).
DEFAULT_COOLDOWN = 5.0

#: Never honour a server Retry-After beyond this (matches engine retry cap).
MAX_COOLDOWN = 60.0

#: After a cooldown expires, space the next requests out for this long.
RECOVERY_WINDOW = 10.0

#: Minimum spacing between the first few probes while recovering from a 429 wave.
RESUME_SPACING = 0.25

#: Number of requests staggered after a cooldown before normal pacing resumes.
#: A short bounded ramp avoids a synchronized wake-up storm without throttling
#: an entire completed download for the whole recovery window.
RESUME_PROBES = 4

#: Upper bound on remembered origins.
MAX_ENTRIES = 256


def parse_retry_after(
    value: object,
    now: Optional[float] = None,
) -> Optional[float]:
    """Parse an HTTP ``Retry-After`` value into seconds, or ``None``.

    Accepts both RFC forms: non-negative delta-seconds and an HTTP-date.
    Malformed, negative, non-finite and empty values return ``None`` so the
    caller can apply its own safe default rather than guessing.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        try:
            seconds = float(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(seconds):
            return None
        return seconds
    try:
        target = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if target is None:
        return None
    try:
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        current = (
            float(now)
            if now is not None
            else datetime.now(timezone.utc).timestamp()
        )
        seconds = target.timestamp() - current
    except (OverflowError, OSError, ValueError):
        return None
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def retry_after_from_headers(headers) -> Optional[float]:
    """Extract and parse ``Retry-After`` from a response-header mapping."""
    if not headers:
        return None
    raw = None
    try:
        raw = headers.get("Retry-After")
    except Exception:
        raw = None
    if raw is None:
        try:
            for key, value in headers.items():
                if str(key).lower() == "retry-after":
                    raw = value
                    break
        except Exception:
            raw = None
    if raw is None:
        return None
    return parse_retry_after(raw)


def _normalise_key(url_or_origin: str) -> str:
    text = str(url_or_origin or "").strip()
    if not text:
        return ""
    return origin_key(text)


class OriginCooldownError(requests.ConnectionError):
    """A redirect hop was refused because its origin is still cooling down."""

    def __init__(self, url: str, retry_after: float) -> None:
        super().__init__(
            "redirect target origin is cooling down after HTTP 429 "
            f"({retry_after:.1f}s remaining)"
        )
        self.url = url
        self.retry_after = max(0.0, float(retry_after))


@dataclass
class OriginRateState:
    key: str
    cooldown_until: float = 0.0
    recovery_until: float = 0.0
    next_probe_at: float = 0.0
    events: int = 0
    last_event_at: float = 0.0
    recovery_probes_left: int = 0

    def expired(self, now: float) -> bool:
        return now >= max(self.cooldown_until, self.recovery_until)


class OriginRateLimiter:
    """Thread-safe, bounded, expiring per-origin cooldown coordinator."""

    def __init__(
        self,
        *,
        default_cooldown: float = DEFAULT_COOLDOWN,
        max_cooldown: float = MAX_COOLDOWN,
        recovery_window: float = RECOVERY_WINDOW,
        resume_spacing: float = RESUME_SPACING,
        resume_probes: int = RESUME_PROBES,
        max_entries: int = MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.default_cooldown = max(0.0, float(default_cooldown))
        self.max_cooldown = max(1.0, float(max_cooldown))
        self.recovery_window = max(0.0, float(recovery_window))
        self.resume_spacing = max(0.0, float(resume_spacing))
        self.resume_probes = max(0, int(resume_probes))
        self.max_entries = max(1, int(max_entries))
        self._clock = clock
        self._cond = threading.Condition()
        self._states: dict[str, OriginRateState] = {}

    # ------------------------------------------------------------------ #
    # Internal helpers (caller holds the condition lock)
    # ------------------------------------------------------------------ #

    def _purge_locked(self, now: float) -> None:
        for key in [k for k, s in self._states.items() if s.expired(now)]:
            self._states.pop(key, None)
        while len(self._states) > self.max_entries:
            oldest = min(
                self._states,
                key=lambda k: self._states[k].last_event_at,
            )
            self._states.pop(oldest, None)

    def _get_live_locked(
        self, key: str, now: float
    ) -> Optional[OriginRateState]:
        if not key:
            return None
        state = self._states.get(key)
        if state is not None and state.expired(now):
            self._states.pop(key, None)
            state = None
        return state

    # ------------------------------------------------------------------ #
    # Recording and inspection
    # ------------------------------------------------------------------ #

    def note_rate_limit(
        self,
        url_or_origin: str,
        retry_after: Optional[float] = None,
        *,
        default_cooldown: Optional[float] = None,
        now: Optional[float] = None,
    ) -> float:
        """Record a 429/rate-limit response for an origin.

        Returns the newly effective cooldown remaining in seconds.  Passing a
        later event with a later deadline only extends the cooldown.  The state
        is never shortened by a smaller/zero Retry-After on a later response, so
        two workers cannot fight over the quiet period.
        """
        key = _normalise_key(url_or_origin)
        if not key:
            return 0.0
        fallback = (
            self.default_cooldown
            if default_cooldown is None
            else max(0.0, float(default_cooldown))
        )
        if retry_after is None:
            delay = fallback
        else:
            try:
                delay = float(retry_after)
            except (TypeError, ValueError, OverflowError):
                delay = fallback
            if not math.isfinite(delay) or delay < 0.0:
                delay = fallback
        delay = min(delay, self.max_cooldown)
        with self._cond:
            current = self._clock() if now is None else float(now)
            self._purge_locked(current)
            state = self._states.get(key)
            if state is None:
                state = OriginRateState(key=key)
                self._states[key] = state
            elif len(self._states) > self.max_entries:
                # Reinsert as most-recently-used for deterministic eviction.
                self._states.pop(key, None)
                self._states[key] = state
            deadline = current + delay
            state.cooldown_until = max(state.cooldown_until, deadline)
            state.recovery_until = max(
                state.recovery_until,
                state.cooldown_until + self.recovery_window,
            )
            state.next_probe_at = max(state.next_probe_at, state.cooldown_until)
            state.recovery_probes_left = self.resume_probes
            state.events += 1
            state.last_event_at = current
            self._purge_locked(current)
            remaining = max(0.0, state.cooldown_until - current)
            self._cond.notify_all()
            return remaining

    def state(self, url_or_origin: str) -> Optional[OriginRateState]:
        """Return a copy-like snapshot of the origin state for diagnostics/tests."""
        key = _normalise_key(url_or_origin)
        if not key:
            return None
        with self._cond:
            now = self._clock()
            state = self._get_live_locked(key, now)
            if state is None:
                return None
            return OriginRateState(**vars(state))

    def gate_remaining(self, url_or_origin: str) -> float:
        """Seconds until a request to the origin may be issued.

        Includes both active cooldown and recovery spacing.  Does not reserve a
        slot; call :meth:`claim_probe` immediately before issuing a request.
        """
        key = _normalise_key(url_or_origin)
        if not key:
            return 0.0
        with self._cond:
            now = self._clock()
            state = self._get_live_locked(key, now)
            if state is None:
                return 0.0
            remaining = state.cooldown_until - now
            if remaining > 0.0:
                return remaining
            if now < state.recovery_until and now < state.next_probe_at:
                return state.next_probe_at - now
            return 0.0

    # ------------------------------------------------------------------ #
    # Waiting / claiming
    # ------------------------------------------------------------------ #

    def wait_until_cooldown(
        self,
        url_or_origin: str,
        should_stop: Optional[Callable[[], bool]] = None,
        poll: float = 0.25,
    ) -> bool:
        """Block while the origin is in cooldown.

        ``should_stop`` is polled at least every ``poll`` seconds (and whenever
        the cooldown is extended) so cancellation stays responsive.  Returns
        ``False`` if stopped before the cooldown ended, ``True`` otherwise.
        Does not hold any connection/governor slot; callers must wait outside
        their slots.
        """
        key = _normalise_key(url_or_origin)
        if not key:
            return True
        poll = max(0.02, float(poll))
        with self._cond:
            while True:
                if should_stop is not None and should_stop():
                    return False
                now = self._clock()
                state = self._get_live_locked(key, now)
                if state is None:
                    return True
                remaining = state.cooldown_until - now
                if remaining <= 0.0:
                    return True
                self._cond.wait(timeout=min(remaining, poll))

    def claim_probe(
        self,
        url_or_origin: str,
        *,
        now: Optional[float] = None,
    ) -> float:
        """Reserve the next allowed request slot for an origin.

        Returns ``0.0`` and reserves one probe slot when the request may be sent
        now.  Returns a positive wait (without reserving) when the origin is in
        cooldown or the recovery staggered slot is still in the future.  During a
        recovery window the first worker reserves a slot immediately and the next
        is spaced by ``resume_spacing``; this turns simultaneous wake-ups into a
        gradual resumption instead of a retry storm.
        """
        key = _normalise_key(url_or_origin)
        if not key:
            return 0.0
        with self._cond:
            current = self._clock() if now is None else float(now)
            state = self._get_live_locked(key, current)
            if state is None:
                return 0.0
            if current < state.cooldown_until:
                return state.cooldown_until - current
            if current < state.recovery_until:
                if current < state.next_probe_at:
                    return state.next_probe_at - current
                if state.recovery_probes_left > 0:
                    state.recovery_probes_left -= 1
                    if state.recovery_probes_left > 0:
                        state.next_probe_at = current + self.resume_spacing
                    else:
                        # Bounded ramp complete: resume normal pacing even if
                        # the recovery window has not expired yet.
                        state.next_probe_at = 0.0
                state.last_event_at = current
                return 0.0
            # Recovery window over; clean up the stale state opportunistically.
            self._states.pop(key, None)
            return 0.0

    # ------------------------------------------------------------------ #
    # Test / explicit reset helpers
    # ------------------------------------------------------------------ #

    def clear(self) -> None:
        with self._cond:
            self._states.clear()
            self._cond.notify_all()

    def active_origins(self) -> int:
        with self._cond:
            self._purge_locked(self._clock())
            return len(self._states)


_GLOBAL_LIMITER = OriginRateLimiter()


def get_origin_rate_limiter() -> OriginRateLimiter:
    return _GLOBAL_LIMITER


def reset_origin_rate_limiter() -> None:
    """Testing / explicit reset helper (does not touch user data)."""
    _GLOBAL_LIMITER.clear()
