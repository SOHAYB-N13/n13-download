"""Lightweight, expiring per-origin server capability/behaviour profile.

Purpose
-------
The Adaptive Connection Controller can already back off when a server starts
rejecting requests, but without memory every new download starts at the full
connection ceiling again and pays the same discovery/rejection cost.  This
module keeps a small in-memory, per-origin hint of the concurrency that last
worked, with a TTL and bounded capacity, so the next download from the same
origin starts at the learned safe level.  It is only a starting hint:

* it never skips URL validation, range probing, ETag/Last-Modified checks or
  integrity verification;
* it never pins a server permanently - entries expire after ``TTL`` seconds
  and are bounded to ``MAX_PROFILES``;
* if a later download succeeds without adverse signals, the hint is slowly
  allowed to grow back toward the configured ceiling (three clean runs raise
  it by one), so a transient bad period cannot cap a host forever inside the
  TTL window;
* nothing is persisted to disk or written into the user's database, so a
  restart starts fresh and old server behaviour can never leak into a new
  session.

The store is thread-safe and clock-injectable for deterministic tests.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlparse

#: How long one learned hint remains valid (seconds).
TTL = 600.0

#: Upper bound on remembered origins (LRU-ish eviction by oldest last_seen).
MAX_PROFILES = 256


def origin_key(url: str) -> str:
    """Stable per-origin key: ``scheme://host:port`` (default ports included)."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        scheme = (parsed.scheme or "").lower()
        port = parsed.port
        if port is None:
            port = 443 if scheme == "https" else (80 if scheme == "http" else 0)
        return f"{scheme}://{host}:{port}"
    except (ValueError, TypeError):
        return ""


@dataclass
class ServerProfile:
    key: str
    safe_connections: int = 0     # 0 = no learned cap (use full ceiling)
    ceiling: int = 0              # ceiling observed when the hint was learned
    samples: int = 0
    adverse_events: int = 0
    consecutive_clean: int = 0
    last_seen: float = 0.0
    expires_at: float = 0.0

    def is_expired(self, now: float) -> bool:
        return self.expires_at <= now


class ServerProfileStore:
    """Thread-safe expiring profile registry."""

    def __init__(
        self,
        ttl: float = TTL,
        max_entries: int = MAX_PROFILES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = max(1.0, float(ttl))
        self._max_entries = max(1, int(max_entries))
        self._clock = clock
        self._lock = threading.Lock()
        self._profiles: dict[str, ServerProfile] = {}

    def _purge_locked(self, now: float) -> None:
        expired = [key for key, prof in self._profiles.items() if prof.is_expired(now)]
        for key in expired:
            self._profiles.pop(key, None)
        # Oldest-recorded origin is evicted first (dict preserves insertion
        # order; record() moves updated entries to the end).
        while len(self._profiles) > self._max_entries:
            self._profiles.pop(next(iter(self._profiles)))

    def get(self, key: str) -> Optional[ServerProfile]:
        if not key:
            return None
        now = self._clock()
        with self._lock:
            prof = self._profiles.get(key)
            if prof is None:
                return None
            if prof.is_expired(now):
                self._profiles.pop(key, None)
                return None
            if len(self._profiles) > self._max_entries:
                self._purge_locked(now)
            return ServerProfile(**vars(prof))

    def clear(self) -> None:
        with self._lock:
            self._profiles.clear()

    def record(
        self,
        key: str,
        *,
        ok: bool,
        connections: int,
        ceiling: int,
        adverse: bool,
        fair_share_capped: bool = False,
    ) -> Optional[ServerProfile]:
        """Update the profile after one adaptive download attempt.

        ``connections`` is the effective concurrency at completion (governor
        max_active); ``ceiling`` is the download's un-fair-shared policy
        ceiling.  ``adverse`` means the controller actually had to reduce
        concurrency because of server errors/retry pressure.  A session that
        was only capped by the process-wide fair share does not poison a
        server's profile.
        """
        if not key:
            return None
        now = self._clock()
        connections = max(1, int(connections or 1))
        ceiling = max(1, int(ceiling or connections))
        with self._lock:
            self._purge_locked(now)
            prof = self._profiles.get(key)
            if prof is None:
                prof = ServerProfile(key=key)
            else:
                # Mark as recently used by moving to the end of the order.
                self._profiles.pop(key, None)
            self._profiles[key] = prof
            prof.samples += 1
            prof.last_seen = now
            prof.expires_at = now + self._ttl
            prof.ceiling = ceiling
            if adverse:
                prof.adverse_events += 1
                prof.consecutive_clean = 0
                current = prof.safe_connections if prof.safe_connections > 0 else ceiling
                # Never lower the remembered hint because of a fair-share cap
                # that was imposed by this process rather than the server.
                if not fair_share_capped:
                    new_safe = max(1, min(current, connections, ceiling))
                    prof.safe_connections = new_safe if new_safe < ceiling else 0
            elif ok:
                prof.consecutive_clean += 1
                if prof.safe_connections > 0:
                    if fair_share_capped:
                        # No evidence about the server at this concurrency.
                        prof.consecutive_clean = 0
                    elif prof.consecutive_clean >= 3:
                        prof.safe_connections = min(
                            ceiling, prof.safe_connections + 1
                        )
                        prof.consecutive_clean = 0
                        if prof.safe_connections >= ceiling:
                            prof.safe_connections = 0
            if len(self._profiles) > self._max_entries:
                self._purge_locked(now)
            return ServerProfile(**vars(prof))

    def suggest_connections(self, key: str, ceiling: int) -> int:
        """Starting connection hint for the origin, clamped to ``ceiling``."""
        ceiling = max(1, int(ceiling or 1))
        prof = self.get(key)
        if prof is None or prof.safe_connections <= 0:
            return ceiling
        return max(1, min(ceiling, prof.safe_connections))


_GLOBAL_STORE = ServerProfileStore()


def get_server_profiles() -> ServerProfileStore:
    return _GLOBAL_STORE


def reset_server_profiles() -> None:
    """Testing / explicit reset helper (does not affect user data)."""
    _GLOBAL_STORE.clear()
