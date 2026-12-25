"""Structured report and timeline types for the download engine."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from core.download_engine.constants import log


class DownloadTimeline:
    """Phase timestamps for one download, for diagnostics that explain delays.

    The point is to separate *genuine* server/network delay from engine delay.
    ``metadata=0.02s headers=0.05s first_byte=12.40s`` says the server took
    twelve seconds to produce a body byte; ``metadata=7.90s`` says our own
    metadata step did.  A single INFO summary is logged per download and each
    mark is also emitted at DEBUG, so verbose detail is opt-in and cheap.

    Thread-safe: parts of one download mark concurrently.
    """

    __slots__ = ("_t0", "_order", "_at", "_lock")

    def __init__(self) -> None:
        self._t0 = time.monotonic()
        self._order: List[str] = []
        self._at: dict = {}
        self._lock = threading.Lock()

    def mark(self, name: str) -> float:
        """Record *name* once (later calls are ignored) and return its offset."""
        now = time.monotonic() - self._t0
        with self._lock:
            if name in self._at:
                return self._at[name]
            self._order.append(name)
            self._at[name] = now
        log.debug("TIMELINE %-12s %.3fs", name, now)
        return now

    def get(self, name: str) -> Optional[float]:
        with self._lock:
            return self._at.get(name)

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._t0

    def summary(self) -> str:
        with self._lock:
            return " ".join(f"{n}={self._at[n]:.2f}s" for n in self._order)

    def as_dict(self) -> dict:
        """Phase offsets keyed by name, for structured diagnostics."""
        with self._lock:
            return {n: round(self._at[n], 3) for n in self._order}


@dataclass
class SegmentReport:
    """What one byte-range segment actually achieved.

    ``written`` is read back from the part file rather than taken from a
    running counter, so a buffered-but-unflushed write cannot be counted as
    delivered.
    """

    index: int
    start: int
    end: int
    expected: int
    written: int
    complete: bool

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "start": self.start,
            "end": self.end,
            "expected": self.expected,
            "written": self.written,
            "complete": self.complete,
        }


@dataclass
class DownloadReport:
    """Structured, redaction-safe account of one download attempt.

    Answers, for a single transfer: which strategy ran, what the server
    claimed, how many bytes each segment really holds, where the time went,
    and — the part that matters most — whether completion was *verified* or
    merely *assumed*.

    ``integrity`` is deliberately three-valued, because collapsing it to a
    boolean is how a truncated media file gets reported as a success:

    ``verified``
        Every segment held its exact byte count, the assembled file matched
        the declared length, and the checksum matched when one was supplied.
    ``unverifiable``
        The server never declared a length.  The bytes are consistent with
        what was received, but nothing independent confirms the file is whole.
    ``failed``
        Not completed, or a check rejected the result.

    ``url`` is redacted: a signed link carries its authorisation in the query
    string, and this record is meant to be safe to log or attach to a bug
    report.
    """

    url: str = ""
    host: str = ""
    strategy: str = ""            # "ranged" | "single-stream"
    range_supported: bool = False
    length_known: bool = False
    expected_length: int = 0
    bytes_written: int = 0
    segments: List[SegmentReport] = field(default_factory=list)
    peak_connections: int = 0       # measured client-side, not a server counter
    ttfb: Optional[float] = None
    duration: float = 0.0
    integrity: str = "failed"     # verified | unverifiable | failed
    validation: str = ""          # the completion gate's own verdict
    failure_reason: str = ""
    timeline: Dict[str, float] = field(default_factory=dict)
    counters: Dict[str, Any] = field(default_factory=dict)
    checksum_verified: bool = False
    verification_scope: str = ""  # structural | structural+checksum | none/failed

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "host": self.host,
            "strategy": self.strategy,
            "range_supported": self.range_supported,
            "length_known": self.length_known,
            "expected_length": self.expected_length,
            "bytes_written": self.bytes_written,
            "segments": [s.to_dict() for s in self.segments],
            "peak_connections": self.peak_connections,
            "ttfb": self.ttfb,
            "duration": round(self.duration, 3),
            "integrity": self.integrity,
            "validation": self.validation,
            "verification_scope": self.verification_scope,
            "checksum_verified": self.checksum_verified,
            "failure_reason": self.failure_reason,
            "timeline": dict(self.timeline),
            "counters": dict(self.counters),
        }
