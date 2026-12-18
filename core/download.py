"""Multi-threaded download engine.

Optimisation notes
==================
1.  **Socket buffer tuning** — set in :class:`core.session._OptimisedAdapter`
    via ``SO_RCVBUF`` / ``SO_SNDBUF`` (4 MB / 512 KB) so the TCP window
    can handle high-BDP links without stalling.

2.  **Lock-free cancellation** — ``DownloadContext._cancel_event`` is a
    :class:`threading.Event` whose ``is_set()`` is lock-free in the hot
    download loop, replacing the previous class-level mutex that was
    acquired on *every iteration*.

3.  **Progress batching** — each worker accumulates bytes locally and
    flushes to shared state only when a threshold is crossed, reducing
    lock acquisitions from every chunk (4 MB → 25+ /s) to every
    ``_PROGRESS_FLUSH_THRESHOLD`` bytes (~4× fewer on average).

4.  **Progress callback throttle** — external callbacks (GUI, CLI) are
    limited to ~20 Hz so they never become the bottleneck.

5.  **Thread pool reuse** — a module-level :class:`ThreadPoolExecutor`
    is shared across downloads (lazy-created, auto-scaled) to avoid the
    overhead of creating / destroying threads on every ``download_file``
    call.

6.  **Content negotiation** — ``Accept-Encoding`` is *not* set in request
    headers, allowing urllib3 to negotiate gzip/deflate/brotli with the
    server.  Transparent decompression in C (zlib) adds ~1 % CPU per
    100 MB/s — negligible vs the improved CDN compatibility.
"""

from __future__ import annotations

import logging
import random
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed, wait as futures_wait
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import requests
from rich.progress import Progress

from config.settings import AppConfig
from core.context import DownloadContext
from core.budget import ConnectionMeter, sync_connection_budget
from core.merge import merge_parts
from core.optimizer import MANUAL_MODE, is_adaptive
from core.part_scheduler import PartCoordinator, build_split_floor
from core.parts import (
    DownloadPart,
    build_direct_parts,
    build_parts,
    remap_parts_for_resume,
)
from core.progress import ProgressLedger
from core.rate_limit import (
    get_origin_rate_limiter,
    parse_retry_after,
    retry_after_from_headers,
)
from core.server_intelligence import get_server_profiles, origin_key
from core.session import SessionManager
from core.speed import SpeedTracker
from core.state import DownloadState
from core.throttle import BandwidthLimiter, get_global_limiter, sync_limiter_from_config
from core.errors import BlockedURLError, friendly_error_message, redact_secrets
from core.urls import looks_like_filename, url_filename
from core.utils import (
    build_browser_headers,
    calculate_checksum,
    detect_hash_algorithm,
    fit_filename,
    format_size,
    is_html_error_response,
    safe_rename,
    unique_filepath,
)
from ui.progress import create_download_progress

# ---------------------------------------------------------------------------
# Part-transfer thread-pool — one executor per download_file() call.
#
# A single process-wide pool was tried first, to avoid executor construction
# on every call.  It turned one stalled transfer into a process-wide freeze:
# part threads blocked on a socket that has stopped delivering keep their
# worker, and because the pool is only ever grown, a download that needs the
# same capacity waits in the queue forever instead of transferring.  The
# executor is cheap next to a network transfer, so each download now owns its
# own and releases it as soon as its futures are collected.
# ---------------------------------------------------------------------------

# Progress flush threshold: local accumulation before hitting shared
# state (reduces lock contention). 256 KB is a good balance — frequent
# enough for responsive UI, infrequent enough to avoid lock storms.
_PROGRESS_FLUSH_THRESHOLD = 256 * 1024

# Max progress callback frequency (Hz).  20 Hz = every 50 ms.
_CALLBACK_INTERVAL = 0.05

# Longest a byte counter may go unflushed.  Without a time bound the UI only
# learned about data when the byte threshold was crossed, which on a slow link
# meant the bar sat still for tens of seconds and then jumped.
_PROGRESS_FLUSH_INTERVAL = 0.10

# ---------------------------------------------------------------------------
# Read slice and the pre-first-byte budget.
#
# ``iter_content(n)`` blocks until n bytes are buffered, so the read size IS the
# progress granularity.  With the 4 MB default chunk a 200 KB/s link delivered
# its first progress update only after ~20 s — the bar sat still and then jumped
# by a whole chunk, which is exactly the "progress jumps forward" report.  Reads
# are therefore sliced; the file write stays buffered, so throughput is
# unaffected while accounting becomes smooth and resume granularity finer.
# ---------------------------------------------------------------------------
_READ_SLICE = 512 * 1024

# Shared direct-layout writes are accumulated from small streaming read
# fragments and flushed as one bounded batch (or after this interval on a slow
# link), so network-progress granularity stays fine while disk write/flush
# syscalls stay coarse.  ``part.written`` advances only at a flush, keeping the
# resume frontier durable and the steal frontier exact.
_PART_WRITE_BATCH = 512 * 1024
_PART_FLUSH_INTERVAL = 0.2

# Per-part write buffer.
#
# This is user-space memory held by *every* part thread until it fills, so the
# cost multiplies by the part count: the previous 8 MB per part meant a
# 16-part download (the default thread count) pinned 128 MB of buffers before
# anything reached the disk, and three concurrent downloads could hold ~384 MB.
# Measured on this machine, 8 parts at 8 MB grew the working set by 71 MB
# versus 9 MB for a single stream.
#
# Reads arrive in `_READ_SLICE` chunks, so 1 MB still coalesces them into large
# sequential writes; the Windows file cache does the rest.  Benchmarked before
# and after: no throughput change on loopback (which is the only link this
# harness can measure honestly).
_PART_WRITE_BUFFER = 1024 * 1024

# Wall-clock cap for "connected but no body byte yet".  Without it, six startup
# attempts at a 15 s read timeout left a dead-but-accepting server frozen for
# ~98 s before the user saw an error.
#
# This is a *floor*: the real budget is derived from the user-visible
# ``startup_read_timeout`` (see _startup_budget), so raising that setting
# actually helps a slow server instead of being silently defeated by a fixed
# ceiling.
_STARTUP_TOTAL_BUDGET = 20.0
# How much longer than a single read the whole phase may take (room for a
# retry after a fast failure).
_STARTUP_BUDGET_MARGIN = 5.0
# Attempts allowed before the first byte.  The generic retry budget (15) is far
# too many when every attempt is a cheap failure: a refused port spent 26 s
# cycling them.  Four is enough to ride out a restart and short enough that a
# dead host is reported quickly.
_STARTUP_MAX_ATTEMPTS = 4
# Pre-first-byte backoff cap.  These attempts are cheap, so the exponential
# ladder's long tails (8 s, 16 s) only delay the honest error; the total budget
# is what bounds the phase.
_STARTUP_MAX_BACKOFF = 1.0

log = logging.getLogger("n13")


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


def _new_part_pool(max_workers: int) -> ThreadPoolExecutor:
    """Create the executor that runs one download's part transfers.

    Scoped to a single ``download_file`` call so a part thread that is stuck
    on a dead peer can never occupy a worker another download needs.
    """
    return ThreadPoolExecutor(
        max_workers=max_workers,
        thread_name_prefix="n13-dl",
    )


# HTTP status codes that are worth retrying (transient/server-side).
_RETRYABLE_STATUS = frozenset(
    {408, 425, 429, 500, 502, 503, 504}
)
# Status codes that mean "do not bother retrying" (client-side/permanent).
_FATAL_STATUS = frozenset(range(400, 500)) - _RETRYABLE_STATUS

# A server-supplied ``Retry-After`` is honoured, but never beyond this, so a
# broken or hostile value cannot park a download (and its queue slot) for hours.
_RETRY_AFTER_CAP = 60.0

# Write-buffer flush threshold: accumulate chunks in memory and flush to disk
# in larger blocks to reduce syscall overhead on every part download.

# Pre-first-byte retry budget.  Before ANY byte has been received, retries use
# a fast, bounded schedule (0.5 / 1 / 2 s) and a hard attempt cap so a flaky
# server can never stall the download startup for tens of seconds.  Once the
# transfer has begun, the normal (more tolerant) retry behaviour applies.
_STARTUP_RETRY_BASE = 0.5
_STARTUP_RETRY_CAP = 2.0

# Pre-first-byte request timeouts (connect, read) — short so a dead-but-
# accepting endpoint fails within a bounded time.
_DOWNLOAD_TIMEOUT = (30, 120)

#: Longest a healthy transfer may go without receiving a single byte before the
#: connection is abandoned and re-issued from the offset already on disk.
#:
#: This is a *stall* threshold, not an inactivity timeout for the whole
#: download: it only fires when the socket itself delivers nothing.  The old
#: value (the 120 s read timeout above) meant a connection that went silent
#: mid-transfer kept a governor slot for two minutes, which is exactly what
#: "the speed drops to zero and then jumps back" looks like.  Twenty seconds is
#: long enough that no healthy link trips it — bytes arriving at 10 KB/s still
#: reset the clock every second.
STALL_TIMEOUT = 20.0

#: A stall is a transport hiccup, not a server rejection, so the retry is
#: immediate-ish instead of walking the exponential backoff ladder.
_STALL_RETRY_DELAY = 0.5

#: A connection that dropped/reset *after* body bytes were written is also a
#: transport hiccup: the bytes already on disk are proven and the retry resumes
#: from them.  Re-issue the range quickly (bounded exponential) rather than
#: sleeping the configured 3 s rejection backoff for what is usually a
#: transient socket reset.  A genuine retry storm is still handled separately
#: by SmartOptimizer.note_retry().
_RESUME_RETRY_BASE = 0.25


def _response_socket(response):
    """Find the live socket behind a streamed response, or ``None``.

    urllib3 2.x clears ``HTTPConnection.sock`` as soon as a streamed response is
    handed to the caller, so the only reliable route is the ``http.client``
    response underneath: ``raw._fp`` (``HTTPResponse``) -> ``.fp``
    (``BufferedReader``) -> ``.raw`` (``SocketIO``) -> ``._sock``.

    Both layouts are tried because the older one is still valid for
    non-streamed responses.  Returning ``None`` is not an error: the caller
    then leaves the request's own timeout in place.
    """
    raw = getattr(response, "raw", None)
    if raw is None:
        return None
    candidates = []
    try:
        conn = getattr(raw, "_connection", None)
        if conn is not None:
            candidates.append(getattr(conn, "sock", None))
    except Exception:
        pass
    try:
        inner = getattr(getattr(raw, "_fp", None), "fp", None)
        inner = getattr(inner, "raw", None)
        candidates.append(getattr(inner, "_sock", None))
    except Exception:
        pass
    for sock in candidates:
        if sock is not None:
            return sock
    return None


def _iter_response_fragments(response, chunk_size: int):
    """Yield response body fragments as soon as bytes arrive, coalesced lightly.

    ``urllib3.HTTPResponse.read1`` returns whatever one socket read produced
    instead of blocking until a full slice is buffered.  Raw reads are
    coalesced into ~256 KiB pieces (or after ~0.2 s when the link is slow) so
    the download loop sees liveness every few hundred milliseconds and pays
    loop/lock cost at a bounded rate.  Requests without a readable raw stream
    fall back to ``iter_content``.
    """
    raw = getattr(response, "raw", None)
    read1 = getattr(raw, "read1", None)
    if read1 is None:
        yield from response.iter_content(chunk_size)
        return
    max_yield = max(4096, int(chunk_size))
    target_yield = min(256 * 1024, max_yield)
    raw_read = getattr(raw, "read", None)
    acc = bytearray()
    last_yield = time.monotonic()
    started = last_yield
    received = 0
    fast_mode = False
    while True:
        if fast_mode and raw_read is not None:
            try:
                data = raw_read(max_yield, decode_content=True)
            except requests.RequestException:
                raise
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as exc:
                raise requests.ConnectionError(str(exc)) from exc
            if not data:
                return
            yield data
            continue
        try:
            data = read1(max_yield, decode_content=True)
        except requests.RequestException:
            raise
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:
            raise requests.ConnectionError(str(exc)) from exc
        if not data:
            if acc:
                yield acc
            return
        acc.extend(data)
        received += len(data)
        now = time.monotonic()
        # On a fast link, switch to buffered reads (fewer Python-level calls
        # and better TCP batching).  Slow links keep read1's liveness; if a
        # fast link later stalls, the watchdog aborts it and the retry starts
        # in slow/liveness mode again.
        if (
            raw_read is not None
            and received >= 512 * 1024
            and now - started >= 0.05
            and received / max(1e-6, now - started) >= 1280 * 1024
        ):
            fast_mode = True
            if acc:
                yielded = acc
                acc = bytearray()
                last_yield = now
                yield yielded
            continue
        if len(acc) >= target_yield or now - last_yield >= 0.2:
            yielded = acc
            acc = bytearray()
            last_yield = now
            yield yielded


def _is_timeout_like(exc: BaseException) -> bool:
    """True when *exc* is, or wraps, a read timeout.

    ``requests`` does not always surface a read timeout as
    ``requests.exceptions.Timeout``: a timeout that urllib3 has already retried
    inside the adapter arrives as a ``ConnectionError`` whose ``reason`` is the
    original ``ReadTimeoutError``.  Classifying by type alone therefore misses
    exactly the case the stall watchdog exists for, so the cause chain is
    walked as well.

    Only the *timeout* family counts.  A reset, a refused connection or an
    HTTP error is a rejection and must keep its existing handling.
    """
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (requests.exceptions.Timeout, socket.timeout)):
            return True
        if type(current).__name__ in ("ReadTimeoutError", "TimeoutError", "Timeout"):
            return True
        # urllib3 puts the real cause in ``reason``; requests and Python use
        # the chaining attributes; and ``requests`` wraps the adapter's
        # ``MaxRetryError`` positionally, so ``args[0]`` is walked too.
        nxt: Optional[BaseException] = None
        for candidate in (
            getattr(current, "reason", None),
            getattr(current, "__cause__", None),
            getattr(current, "__context__", None),
        ):
            if isinstance(candidate, BaseException):
                nxt = candidate
                break
        if nxt is None:
            args = getattr(current, "args", ())
            if args and isinstance(args[0], BaseException):
                nxt = args[0]
        current = nxt
    return False


def _retry_after_seconds(exc: BaseException) -> Optional[float]:
    """The server's ``Retry-After`` instruction, in seconds, if it gave one.

    Accepts both forms the RFC allows: a delay in seconds and an HTTP-date.
    Returns ``None`` when the header is absent or unparseable — an absent
    instruction is not the same as "retry immediately".
    """
    response = getattr(exc, "response", None)
    if response is None:
        # A redirect hop refused because of an active origin cooldown carries
        # the remaining wait directly (not as a response object).
        direct = getattr(exc, "retry_after", None)
        if direct is not None:
            try:
                value = float(direct)
            except (TypeError, ValueError, OverflowError):
                return None
            if value == value and value not in (float("inf"), float("-inf")):
                return max(0.0, value)
        return None
    return retry_after_from_headers(getattr(response, "headers", {}) or {})


def _retry_delay(attempt: int, config: AppConfig, status: Optional[int] = None,
                 started: bool = False, retry_after: Optional[float] = None) -> float:
    """Compute the next backoff delay, capped and jittered.

    ``started=False`` (no byte received yet) uses a fast bounded schedule —
    the startup must never be gated by a long sleep chain.  ``started=True``
    keeps the configured exponential backoff for in-transfer retries.

    ``retry_after`` (from a ``429``/``503`` response) raises the delay to what
    the server asked for, capped by :data:`_RETRY_AFTER_CAP` so it can never
    stall the transfer indefinitely.
    """
    if not started:
        base = min(_STARTUP_RETRY_BASE, config.retry_delay)
        backoff = 2.0
        cap = min(_STARTUP_RETRY_CAP, config.retry_max_delay)
    else:
        base = config.retry_delay
        backoff = config.retry_backoff
        cap = config.retry_max_delay
    delay = base * (backoff ** (attempt - 1))
    delay = min(delay, cap)
    # Decorrelated jitter in [delay*(1-j), delay*(1+j)].
    jitter = config.retry_jitter
    delay *= 1.0 - jitter + random.random() * (2 * jitter)
    delay = max(0.0, delay)
    if retry_after is not None:
        delay = max(delay, min(retry_after, _RETRY_AFTER_CAP))
    return delay


def _interruptible_sleep(seconds: float, control=None) -> bool:
    """Sleep in short slices so a cancel request is honoured within ~0.25 s.

    Checks both the process-global ``DownloadContext._cancel_event`` (for CLI
    downloads) and the per-task ``control`` (for queue downloads).  Returns
    ``True`` when the full delay elapsed, ``False`` when cancelled.
    """
    cancel_event = DownloadContext._cancel_event
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if cancel_event.is_set():
            return False
        if control is not None and control.cancelled:
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        time.sleep(min(0.25, remaining))


def _is_retryable_exception(exc: BaseException) -> tuple[bool, Optional[int]]:
    """Classify an exception as (retryable, status_code).

    Connection/timeout errors are transient.  HTTP errors are retryable only
    for server-side or explicit-retry status codes.  A refusal by the URL
    security policy, a redirect loop, and a malformed URL are all permanent:
    retrying them can never change the outcome, so they must not consume the
    retry budget (which used to mean 15 pointless attempts and a long stall
    before the honest error surfaced).
    """
    status: Optional[int] = None
    if isinstance(exc, BlockedURLError):
        return False, None
    if isinstance(
        exc,
        (
            requests.TooManyRedirects,
            requests.exceptions.URLRequired,
            requests.exceptions.MissingSchema,
            requests.exceptions.InvalidSchema,
            requests.exceptions.InvalidURL,
        ),
    ):
        return False, None
    if isinstance(exc, requests.HTTPError):
        resp = getattr(exc, "response", None)
        status = resp.status_code if resp is not None else None
        if status is not None:
            if status in _RETRYABLE_STATUS:
                return True, status
            if status in _FATAL_STATUS:
                return False, status
            # Other 4xx/5xx: only the explicit transient set is retried —
            # 501/505 and friends fail fast instead of wasting attempts.
            return False, status
        return True, status
    if isinstance(exc, (requests.ConnectionError, requests.Timeout, ConnectionError)):
        return True, None
    if isinstance(exc, requests.RequestException):
        return True, None
    return False, status


class _RangeState:
    """Shared verdict on whether the parallel byte-range plan is usable.

    Set by the first worker that learns the server will not honour the plan —
    either it answered a ranged request with ``200`` (ranges ignored) or its
    ``Content-Range`` reports a different total than the one the plan was built
    from (metadata changed between the probe and the transfer).  Every other
    worker then stops immediately instead of each fetching the whole file, and
    the orchestrator re-runs the transfer as a single stream.

    A plain ``threading.Event`` is enough: the state only ever goes one way, and
    ``is_set()`` is lock-free on the hot path.
    """

    __slots__ = ("_event",)

    def __init__(self) -> None:
        self._event = threading.Event()

    def mark_unusable(self) -> None:
        self._event.set()

    @property
    def unusable(self) -> bool:
        return self._event.is_set()


def _parse_etag(value: object) -> tuple:
    """Return ``(kind, opaque)`` for an ETag header value.

    Only a quoted tag without the weak ``W/`` prefix is a strong validator.
    Weak and malformed tags are kept as opaque identities but are never
    treated as proof that two byte ranges belong to the same representation.
    """
    text = str(value or "").strip()
    if not text:
        return ("", "")
    if text[:2].lower() == "w/":
        inner = text[2:].strip()
        return ("weak", inner)
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return ("strong", text)
    return ("opaque", text)


def _etag_is_strong(value: object) -> bool:
    return _parse_etag(value)[0] == "strong"


def _header_ci(headers, name: str) -> str:
    """Case-insensitive header read without assuming ``requests`` mapping."""
    if not headers:
        return ""
    try:
        direct = headers.get(name)
    except Exception:
        direct = None
    if direct is not None:
        return str(direct).strip()
    wanted = name.lower()
    try:
        for key, value in headers.items():
            if str(key).lower() == wanted:
                return str(value).strip()
    except Exception:
        pass
    return ""


class _EntityGuard:
    """Standards-aware watcher for the identity of a fetched representation.

    * Strong ETags compare only with strong ETags (exact opaque match).  When
      both sides carry the same strong ETag, a differing Last-Modified is
      metadata noise and does not invalidate the transfer.
    * Weak ETags are compared for equality as weak validators, but never count
      as strong byte-identity proof.
    * Last-Modified is a fallback only when no ETag comparison applies; its
      one-second resolution makes it weaker evidence, not a hash.
    * Missing validators are "cannot tell", matching the historical contract
      for servers that omit them on 206 responses.
    * A redirect that changes the final origin silently invalidates any
      assumption that validators are comparable across responses, so it is
      recorded as a mismatch unless explicitly tolerated under a trusted hash.
    """

    __slots__ = (
        "_lock", "etag", "last_modified", "_mismatch", "_reason",
        "_strong_identity", "_origin", "_origin_changed",
    )

    def __init__(self, etag: str = "", last_modified: str = "") -> None:
        self._lock = threading.Lock()
        self.etag = etag or ""
        self.last_modified = last_modified or ""
        self._mismatch = threading.Event()
        self._reason = ""
        self._strong_identity = False
        self._origin = ""
        self._origin_changed = False

    def _fail_locked(self, reason: str) -> bool:
        self._reason = reason
        self._strong_identity = False
        self._mismatch.set()
        return False

    def observe(self, headers, final_url: Optional[str] = None) -> bool:
        """Record or compare validators; ``False`` means identity conflict."""
        try:
            etag_raw = str(
                headers.get("ETag") or headers.get("etag") or ""
            ).strip()
            modified = str(
                headers.get("Last-Modified")
                or headers.get("last-modified")
                or ""
            ).strip()
        except Exception:  # pragma: no cover - defensive against odd mocks
            try:
                etag_raw = _header_ci(headers, "ETag")
                modified = _header_ci(headers, "Last-Modified")
            except Exception:
                return True

        origin = origin_key(str(final_url or "")) if final_url else ""
        with self._lock:
            if origin:
                if not self._origin:
                    self._origin = origin
                elif origin != self._origin and not self._origin_changed:
                    self._origin_changed = True
                    return self._fail_locked(
                        "final origin changed during transfer"
                    )
            # A guard constructed with no saved state is seeing its first
            # response; record whatever validators it offers.  A seeded guard
            # takes the comparison path below.
            if not self.etag and not self.last_modified:
                self.etag = etag_raw
                self.last_modified = modified
                self._strong_identity = False
                return True

            stored_kind, stored_norm = _parse_etag(self.etag)
            new_kind, new_norm = _parse_etag(etag_raw)
            strong_compared = False
            if self.etag and etag_raw:
                if stored_kind == "strong" and new_kind == "strong":
                    if stored_norm != new_norm:
                        return self._fail_locked(
                            "strong ETag changed"
                        )
                    strong_compared = True
                    self._strong_identity = True
                else:
                    if stored_kind != new_kind or stored_norm != new_norm:
                        return self._fail_locked(
                            "ETag validator changed or lost strength"
                        )
                    # Equal weak/opaque tags are not a strong identity proof.
                    self._strong_identity = False
            elif not self.etag and etag_raw:
                # An earlier response omitted ETag; adopt the first one seen.
                self.etag = etag_raw
                self._strong_identity = False

            if not strong_compared:
                if self.last_modified and modified:
                    if self.last_modified != modified:
                        return self._fail_locked(
                            "Last-Modified changed without a matching strong ETag"
                        )
                elif not self.last_modified and modified:
                    self.last_modified = modified
        return True

    @property
    def changed(self) -> bool:
        return self._mismatch.is_set()

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    @property
    def strong_identity_verified(self) -> bool:
        """True only after a stored strong ETag matched an observed one."""
        with self._lock:
            return bool(
                self._strong_identity
                and not self._mismatch.is_set()
                and not self._origin_changed
            )

    @property
    def origin_changed(self) -> bool:
        with self._lock:
            return self._origin_changed


def _content_range_total(header: str) -> int:
    """The total entity size from a ``Content-Range`` header (``0`` if absent).

    ``"bytes 0-99/1000"`` → ``1000``.  An unknown total (``"bytes 0-99/*"``)
    and a malformed header both yield ``0``, meaning "no information" — never a
    fabricated size.
    """
    try:
        _, _, total = (header or "").partition("/")
        return int(total)
    except (ValueError, TypeError):
        return 0


def _content_range_start(header: str) -> Optional[int]:
    """The first byte offset reported by a ``Content-Range`` header."""
    try:
        unit, _, rest = (header or "").partition(" ")
        if unit.strip().lower() != "bytes":
            return None
        rng, _, _total = rest.partition("/")
        start_text, _, _end_text = rng.partition("-")
        return int(start_text)
    except (ValueError, TypeError):
        return None


def _content_range_span(header: str) -> Optional[tuple]:
    """Parse ``bytes START-END/TOTAL`` into ``(start, end, total)``.

    ``total`` is ``0`` when the server wrote ``*`` (unknown).  Returns ``None``
    when the header is absent, uses another unit, or is malformed — in every
    one of those cases the response cannot be checked against the range that
    was requested, so the caller must not trust it.
    """
    try:
        unit, _, rest = (header or "").partition(" ")
        if unit.strip().lower() != "bytes":
            return None
        rng, sep, total_text = rest.partition("/")
        if not sep:
            return None
        start_text, _, end_text = rng.partition("-")
        start = int(start_text)
        end = int(end_text)
        if start < 0 or end < start:
            return None
        total = 0
        if total_text.strip() != "*":
            total = int(total_text)
            if total <= 0:
                return None
        return start, end, total
    except (ValueError, TypeError):
        return None


def _validate_ranged_response(
    response,
    requested_start: int,
    requested_end: int,
    total_size: int,
) -> tuple:
    """Validate one 206 response against the exact requested byte window.

    Checks status, identity Content-Encoding, Content-Range start/end/total
    bounds and Content-Length agreement (when supplied).  A malformed or
    inconsistent range is never allowed to write bytes into the destination:
    the caller marks the ranged plan unusable and falls back safely.
    """
    if getattr(response, "status_code", None) != 206:
        return False, f"HTTP {getattr(response, 'status_code', None)} instead of 206"
    headers = getattr(response, "headers", {}) or {}
    encoding = str(
        headers.get("Content-Encoding")
        or headers.get("content-encoding")
        or ""
    ).strip().lower()
    if encoding not in ("", "identity", "none"):
        return False, f"compressed 206 response (Content-Encoding: {encoding})"
    header_value = (
        headers.get("Content-Range")
        or headers.get("content-range")
        or ""
    )
    span = _content_range_span(header_value)
    if span is None:
        return False, "206 without a usable Content-Range"
    cr_start, cr_end, cr_total = span
    if cr_start != requested_start:
        return (
            False,
            f"asked for byte {requested_start}, server sent {cr_start}",
        )
    if cr_end < requested_end:
        return (
            False,
            f"206 ended at byte {cr_end}, before requested byte {requested_end}",
        )
    if total_size > 0 and cr_end >= total_size:
        return (
            False,
            f"206 end {cr_end} exceeds declared entity size {total_size}",
        )
    if cr_total > 0:
        if cr_end >= cr_total:
            return (
                False,
                f"206 end {cr_end} is outside total {cr_total}",
            )
        if total_size > 0 and cr_total != total_size:
            return (
                False,
                f"206 total {cr_total} does not match planned total {total_size}",
            )
    declared = headers.get("Content-Length")
    if declared is None:
        declared = headers.get("content-length")
    if declared is not None:
        try:
            declared_int = int(declared)
        except (TypeError, ValueError):
            declared_int = -1
        expected_len = cr_end - cr_start + 1
        if declared_int != expected_len:
            return (
                False,
                f"Content-Length {declared_int} does not match Content-Range "
                f"length {expected_len}",
            )
    return True, ""


def _resume_validator_verdict(
    saved_etag: str,
    saved_modified: str,
    current_etag: str,
    current_modified: str,
) -> str:
    """Classify resume validator evidence: strong, weak, unknown or conflict.

    Strong ETag equality is the only result that proves byte identity.  A
    differing ETag (or different ETag strength) and a differing Last-Modified
    when no strong comparison applies are conflicts.  Missing validators or a
    merely equal weak/LM validator leave identity unproven and require an
    overlap check.
    """
    saved_kind, saved_norm = _parse_etag(saved_etag)
    current_kind, current_norm = _parse_etag(current_etag)
    if saved_kind == "strong" and current_kind == "strong":
        return "strong" if saved_norm == current_norm else "conflict"
    if saved_etag and current_etag:
        if saved_kind != current_kind or saved_norm != current_norm:
            return "conflict"
    if saved_modified and current_modified:
        if saved_modified != current_modified:
            return "conflict"
    if saved_etag and current_etag:
        return "weak"
    return "unknown"


def _parts_within_directory(parts: List[DownloadPart], directory: Path) -> bool:
    """Reject resume state whose part files escape the download directory."""
    try:
        base = directory.resolve()
        for part in parts:
            part.path.resolve().relative_to(base)
    except (ValueError, OSError):
        return False
    return True


def _carry_direct_coverage(
    old_parts: List[DownloadPart], new_parts: List[DownloadPart],
    file_tail: int,
) -> None:
    """Copy proven byte coverage into a new direct-write range plan.

    Direct parts share the destination, so the bytes are already at their
    absolute offsets.  Only the *knowledge* of which prefixes are complete
    has to move: a new range keeps the contiguous prefix that the old ranges
    prove was written.  Anything not proven is re-downloaded.
    """
    intervals: list[tuple[int, int]] = []
    for part in old_parts:
        written = min(part.written, part.size)
        start = part.start
        end = min(start + written, part.end + 1, file_tail)
        if end > start:
            intervals.append((start, end))
    intervals.sort()
    merged: list[tuple[int, int]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    for part in new_parts:
        position = part.start
        while position <= part.end:
            covering = next(
                (span for span in merged if span[0] <= position < span[1]),
                None,
            )
            if covering is None:
                break
            position = covering[1]
        part.written = max(0, min(part.size, position - part.start))


def _fallback_filename(url: str) -> str:
    """Best-effort file name from a URL when the probe supplied none.

    One implementation, shared with the UI's display name and the engine's
    header-based resolver (see :func:`core.urls.url_filename`), so a URL whose
    filename lives in the query string cannot be named three different things
    in three places.  Only a *filename-shaped* answer is accepted here —
    ``url_filename`` falls back to the host, and a file called ``example.com``
    is less useful than the generic name.
    """
    name = url_filename(url)
    return name if name and looks_like_filename(name) else "download"


class DownloadController:
    """Coordinates downloads with injectable dependencies."""

    def __init__(
        self,
        config: AppConfig,
        session_manager: Optional[SessionManager] = None,
        console_print: Optional[Callable[..., None]] = None,
        show_progress: bool = True,
        rate_limiter=None,
    ):
        self.config = config
        # Ensure the session picks up proxy/auth/cookies from the config.
        if session_manager is None:
            session_manager = SessionManager(config)
        else:
            session_manager.configure(config)
        self.session = session_manager
        # A failing log/print callback must never fail the download itself, so
        # every console_print call is guarded.  (Fixes e.g. a cp1252 console
        # choking on the '✓' glyph in the success message.)
        _raw_print = console_print or (lambda *args, **kwargs: None)

        def _safe_print(*args, **kwargs) -> None:
            try:
                _raw_print(*args, **kwargs)
            except Exception:
                pass

        self._print = _safe_print
        self.show_progress = show_progress
        # Last failure, in user-friendly form (read by queue runners).
        self.last_error: str = ""
        # Share one process-wide limiter so UI speed-cap changes apply immediately.
        sync_limiter_from_config(config)
        self._limiter: Optional[BandwidthLimiter] = get_global_limiter()
        # Bound the *total* number of transfer sockets across every download,
        # not just this one's.  See core/budget.py for why the product of
        # per-download ceilings needs an explicit cap.
        self._budget = sync_connection_budget(config)
        if self._limiter and self._limiter.enabled:
            self._print(
                f"[dim]Speed limit: {format_size(self._limiter.max_rate)}/s[/dim]"
            )
        # Optional per-task cap, layered *on top of* the global limiter.  It is
        # ``None`` unless a caller opts in via :meth:`set_task_speed_limit`, so
        # the CLI/TUI and every existing download path are byte-for-byte
        # unaffected.
        self._task_limiter: Optional[BandwidthLimiter] = None
        # Per-download diagnostics + the "first body byte arrived" signal.
        # Reset at the start of every download_file() call, because one
        # controller instance may serve several downloads (CLI, tests).
        self._timeline: Optional[DownloadTimeline] = None
        # Structured diagnostics for the most recent download_file() call.
        # None until a download has run.
        self._report: Optional[DownloadReport] = None
        self._report_state: Dict[str, Any] = {}
        self._first_byte = threading.Event()
        self._first_byte_hook: Optional[Callable[[], None]] = None
        # Seconds the metadata probe already spent on this download, subtracted
        # from the pre-first-byte budget so the two phases cannot add up.
        self._startup_credit: float = 0.0
        # Process-wide origin rate-limit coordinator (shared by every download
        # and metadata probe), injectable for deterministic tests.
        self._origin_limiter = (
            rate_limiter if rate_limiter is not None
            else get_origin_rate_limiter()
        )
        # Per-download observability counters.  A fresh dict is installed at
        # the start of each download attempt; updates are serialised because
        # part workers report concurrently.
        self._metrics_lock = threading.Lock()
        self._metrics: Dict[str, Any] = self._fresh_metrics()
        # Adaptive optimizer for the current download, used to inform it when
        # a global speed cap is enabled/disabled mid-transfer.
        self._active_optimizer = None

    @staticmethod
    def _fresh_metrics() -> Dict[str, Any]:
        return {
            "application_requests": 0,
            # Explicitly zero: both SessionManager transports are built with
            # urllib3 Retry(total=connect=read=status=0); every retry is an
            # application attempt visible in the controller's logs.
            "transport_retries": 0,
            "connection_failures": 0,
            "timeouts": 0,
            "http_status_retries": 0,
            "range_retries": 0,
            "stall_resumes": 0,
            "redirect_hops": 0,
            "origin_cooldowns": 0,
            "origin_waits": 0,
            "origin_wait_ms": 0,
            "rate_limit_responses": 0,
            "watchdog_aborts": 0,
            "slow_sheds": 0,
            "suffix_splits": 0,
        }

    def _count(self, name: str, amount: int = 1) -> None:
        """Increment one diagnostic counter without affecting the hot path."""
        try:
            with self._metrics_lock:
                self._metrics[name] = int(self._metrics.get(name, 0)) + int(amount)
        except Exception:
            pass

    def _counters_snapshot(self) -> Dict[str, Any]:
        with self._metrics_lock:
            return dict(self._metrics)

    # ------------------------------------------------------------------ #
    # Per-download phase reporting
    # ------------------------------------------------------------------ #

    def _fire_first_byte(self) -> None:
        """Announce the first body byte exactly once per download.

        The UI must be able to tell "still connecting" from "transferring": the
        task stays in STARTING until this fires, and only then becomes
        DOWNLOADING.  Reporting DOWNLOADING before the first byte is what made a
        dead server look like a running download for a minute and a half.
        """
        if self._first_byte.is_set():
            return
        self._first_byte.set()
        if self._timeline is not None:
            self._timeline.mark("first_byte")
        hook = self._first_byte_hook
        if hook is not None:
            try:
                hook()
            except Exception:
                pass

    #: Outcomes that mean the download did not finish — the reason is part of
    #: the message for these, because "failed in 2.48s" without a reason leaves
    #: the user (and the next diagnosis) with nothing to act on.
    _FAILURE_OUTCOMES = frozenset({
        "failed", "blocked", "merge-failed", "checksum-mismatch",
    })

    def _build_report(self, url: str) -> "DownloadReport":
        """Assemble this attempt's :class:`DownloadReport`.

        Called from a ``finally``, so it must never raise: diagnostics are
        worth having but never worth breaking a download over.  Every field
        comes from state the transfer already maintains, so there is no second
        source of truth to drift out of sync.
        """
        timeline = self._timeline
        marks = timeline.as_dict() if timeline is not None else {}
        state = getattr(self, "_report_state", None) or {}
        parts = state.get("parts") or []
        succeeded = bool(state.get("ok"))

        # A successful transfer deletes its part files, so their sizes cannot be
        # read afterwards.  Use the snapshot taken while they still existed and
        # only fall back to live stats for paths that never reached that point
        # (failures and cancellations, where the parts are still on disk).
        snapshot = state.get("segments")
        if snapshot is not None:
            segments = list(snapshot)
        else:
            segments = [
                SegmentReport(
                    index=p.index,
                    start=p.start,
                    end=p.end,
                    expected=p.size,
                    written=p.downloaded_size,
                    complete=p.is_complete,
                )
                for p in parts
            ]
        written = sum(s.written for s in segments)
        expected = int(state.get("expected_length") or 0)
        length_known = bool(state.get("length_known"))
        gate = str(state.get("validation") or "")
        checksum_verified = bool(
            succeeded and state.get("checksum_verified")
        )
        structural_verified = bool(
            succeeded and state.get("structural_verified")
        )

        if not succeeded:
            integrity = "failed"
            scope = "failed"
        elif checksum_verified:
            # An externally supplied checksum was actually checked and matched;
            # this is the strongest independent verification the engine can
            # provide without fetching a manifest itself.
            integrity = "verified"
            scope = "structural+checksum"
        elif length_known and structural_verified:
            # Exact segment/length/layout checks passed, but no independent
            # source checksum was supplied.  Callers must read this as
            # structural verification, not proof of source authenticity.
            integrity = "verified"
            scope = "structural"
        else:
            # No declared length or size verification was not performed.
            integrity = "unverifiable"
            scope = "none"

        return DownloadReport(
            url=redact_secrets(url),
            host=(urlparse(url).hostname or ""),
            strategy=str(state.get("strategy") or ""),
            range_supported=bool(state.get("range_supported")),
            length_known=length_known,
            expected_length=expected,
            bytes_written=written,
            segments=segments,
            peak_connections=int(state.get("peak_connections") or 0),
            ttfb=marks.get("first_byte"),
            duration=timeline.elapsed if timeline is not None else 0.0,
            integrity=integrity,
            validation=gate,
            failure_reason=("" if succeeded else redact_secrets(self.last_error or "")),
            timeline=marks,
            counters=self._counters_snapshot(),
            checksum_verified=checksum_verified,
            verification_scope=scope,
        )

    @property
    def last_report(self) -> Optional["DownloadReport"]:
        """Structured record of the most recent download attempt, or None."""
        return self._report

    def _log_timeline(self, url: str, outcome: str) -> None:
        """Emit one INFO line describing where this download spent its time.

        Deliberately one line per download: enough to tell a slow server from a
        slow engine, cheap enough to leave on in production.  The URL is
        redacted — a signed link keeps its authorisation in the query string.

        Failures also carry :attr:`last_error`.  A link delivered by the browser
        extension is added and run without any dialog, so this line is the only
        place its failure can be explained; without the reason the log showed a
        duration with no cause and a delivery could only be diagnosed by
        reproducing it by hand.
        """
        if self._timeline is None:
            return
        reason = (self.last_error or "").strip()
        if outcome in self._FAILURE_OUTCOMES and reason:
            log.info(
                "download %s %s reason=%s (%s)",
                outcome,
                self._timeline.summary(),
                redact_secrets(reason),
                redact_secrets(url),
            )
            return
        log.info(
            "download %s %s (%s)",
            outcome,
            self._timeline.summary(),
            redact_secrets(url),
        )

    def _save_resume_state(self, state_mgr, url: str, total_size: int,
                           parts: List[DownloadPart], threads: int,
                           entity_guard=None, layout: str = "parts",
                           final_url: Optional[str] = None) -> bool:
        """Persist resume state, never letting a sidecar failure abort a transfer.

        ``DownloadState.save`` deliberately raises so callers *can* notice, but
        resume state is auxiliary metadata: a disk-full or permission error while
        writing ``*.dlstate`` must not kill a download that is otherwise fine.
        It is logged as a warning (resume would restart from scratch) and the
        transfer continues - the real destination write will report ENOSPC on
        its own if the disk is genuinely full.
        """
        try:
            resolved_url = (
                final_url
                if final_url is not None
                else (
                    str(getattr(self, "_observed_final_url", "") or "")
                    or str(getattr(self, "_transfer_url", "") or "")
                )
            )
            state_mgr.save(
                url,
                total_size,
                parts,
                threads,
                etag=entity_guard.etag if entity_guard is not None else "",
                last_modified=(
                    entity_guard.last_modified if entity_guard is not None else ""
                ),
                layout=layout,
                final_url=resolved_url,
            )
            return True
        except Exception as exc:  # noqa: BLE001 - auxiliary metadata only
            log.warning(
                "Could not persist resume state for %s (%s); "
                "an interrupted download will restart from scratch",
                redact_secrets(url), exc,
            )
            return False

    def _cleanup_stale_download_artifacts(
        self, file_path: Path, loaded=None
    ) -> list:
        """Delete N13-owned sidecars for *file_path* that are known stale.

        Used only when resume metadata is corrupt, belongs to another entity,
        failed identity validation, or when a fresh transfer starts over the
        same base name.  The destination file itself is never deleted here;
        a fresh direct plan truncates it explicitly.
        """
        removed: list = []
        try:
            parent = file_path.parent
            base_state = file_path.with_suffix(
                file_path.suffix + self.config.state_extension
            )
            base_tmp = file_path.with_suffix(
                file_path.suffix + self.config.temp_extension
            )
            # Paths explicitly named by a loaded state (including legacy
            # repart/temporary layouts) are removed when they sit next to the
            # destination and are not the destination itself.
            if loaded is not None:
                try:
                    base_resolved = file_path.resolve()
                except OSError:
                    base_resolved = file_path
                for part in getattr(loaded, "parts", []) or []:
                    try:
                        candidate = Path(part.path)
                        resolved = candidate.resolve()
                        if resolved == base_resolved:
                            continue
                        resolved.relative_to(parent.resolve())
                    except (OSError, ValueError):
                        continue
                    try:
                        candidate.unlink(missing_ok=True)
                        removed.append(candidate)
                    except OSError:
                        pass
            if parent.is_dir():
                prefix = file_path.name + "."
                for entry in parent.iterdir():
                    try:
                        if not entry.is_file() or not entry.name.startswith(prefix):
                            continue
                        suffix = entry.name[len(prefix):]
                        is_part = (
                            suffix.startswith("part")
                            and suffix[4:].isdigit()
                        )
                        is_repart = False
                        if suffix.startswith("repart-"):
                            tail = suffix[len("repart-"):]
                            ident, sep, idx = tail.rpartition("-")
                            is_repart = bool(
                                sep and len(ident) >= 1 and idx.isdigit()
                                and all(ch in "0123456789abcdef" for ch in ident.lower())
                            )
                        if (
                            entry == base_state
                            or entry == base_tmp
                            or is_part
                            or is_repart
                            or suffix in ("merging", "tmp", "dlstate")
                        ):
                            entry.unlink(missing_ok=True)
                            removed.append(entry)
                    except OSError:
                        continue
        except Exception as exc:  # noqa: BLE001 - cleanup is best-effort
            log.debug("stale artifact cleanup skipped: %s", exc)
        return removed

    def _startup_budget(self) -> float:
        """Wall-clock cap for the whole pre-first-byte phase.

        Derived from the user-visible ``startup_read_timeout`` so that raising
        that setting genuinely tolerates a slower server.  A fixed ceiling would
        silently override it — and a budget shorter than one read timeout is
        self-defeating: the first attempt would be cut off before the server
        could legitimately answer, and the retry would restart the wait from
        zero, failing a healthy server that was about to respond.

        The time the *probe* already spent is subtracted (see
        ``_startup_credit``), so metadata discovery and the transfer share one
        overall deadline.  Before that they were additive — 13 s of probe plus
        20 s of transfer — which is how a dead host reached the reported 35 s
        before the user saw anything.
        """
        try:
            read = float(getattr(self.config, "startup_read_timeout", 0) or 0)
        except (TypeError, ValueError):
            read = 0.0
        budget = max(_STARTUP_TOTAL_BUDGET, read + _STARTUP_BUDGET_MARGIN)
        return max(_STARTUP_TOTAL_BUDGET * 0.4, budget - self._startup_credit)

    def _tighten_read_timeout(self, response, timeout: float) -> None:
        """Shorten this connection's read timeout once the body has started.

        ``requests`` takes a single ``(connect, read)`` pair per request and
        applies it to every read on the connection, so the timeout cannot be
        changed through the public API mid-stream.  Setting it on the socket
        takes effect on the very next read — which is what lets a stall be
        noticed in seconds instead of waiting out the startup budget.

        Every failure path is silent on purpose: if urllib3's internals move,
        the original timeout stands and the transfer is merely slower to give
        up, never wrong.
        """
        sock = _response_socket(response)
        if sock is None:
            return
        try:
            sock.settimeout(timeout)
        except OSError:
            pass

    def _startup_timeouts(self, first_byte_seen: bool,
                          deadline: Optional[float]) -> Optional[tuple]:
        """``(connect, read)`` for this attempt, or ``None`` when out of budget.

        The whole pre-first-byte phase is bounded by ``deadline``, and the first
        attempt is allowed to wait out whatever is left of it: a server that
        needs 15 s for its first byte should simply take 15 s, not be cut off at
        some invented shorter interval and then retried from scratch.

        The bounds cover *every* way the phase can go wrong — a server that says
        nothing, and one that answers 5xx forever — because in both cases not a
        single body byte has arrived and the task would otherwise sit in
        STARTING indefinitely.  Retries still matter for failures that are
        *fast* (a refused connection, an immediate 5xx, a reset), which is
        exactly where the remaining attempts and the 1 s backoff are spent.

        After the first byte the read timeout becomes :data:`STALL_TIMEOUT`
        (or the user's ``stall_timeout``), so a connection that goes silent
        mid-transfer is abandoned in seconds instead of waiting out the generic
        two-minute read timeout.
        """
        if first_byte_seen:
            try:
                stall = float(getattr(self.config, "stall_timeout", 0) or 0)
            except (TypeError, ValueError):
                stall = 0.0
            return (_DOWNLOAD_TIMEOUT[0], max(1.0, stall or STALL_TIMEOUT))
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0.5:
            return None
        try:
            connect_timeout = float(self.config.startup_connect_timeout)
        except (TypeError, ValueError):
            connect_timeout = 10.0
        if remaining is None:
            return (connect_timeout, _DOWNLOAD_TIMEOUT[1])
        return (max(1.0, min(connect_timeout, remaining)), max(1.0, remaining))

    def set_task_speed_limit(self, max_bytes_per_second: int) -> None:
        """Apply a per-download bandwidth cap (0 disables it).

        The cap is enforced in addition to the global ``max_speed_bps`` limit,
        so a single download can be slowed without touching every other
        transfer in the process.
        """
        rate = max(0, int(max_bytes_per_second or 0))
        if rate <= 0:
            self._task_limiter = None
            return
        if self._task_limiter is None:
            self._task_limiter = BandwidthLimiter(rate)
        else:
            self._task_limiter.update_limit(rate)
        self._print(f"[dim]Per-download speed limit: {format_size(rate)}/s[/dim]")

    # ------------------------------------------------------------------ #
    # Request helpers
    # ------------------------------------------------------------------ #
    def smart_request(
        self,
        url: str,
        headers: dict,
        timeout: tuple[int, int] = (30, 120),
        stream: bool = False,
        session=None,
    ) -> requests.Response:
        """Issue one explicit application-level request (no hidden retries).

        Both transports are configured with zero urllib3 retries, so this call
        is exactly one wire attempt.  Retry policy belongs to the controller's
        bounded part/single-stream loops and the probe's explicit fallback.
        Redirect hops followed by requests are counted for diagnostics.
        """
        sess = session if session is not None else self.session.session
        self._count("application_requests")
        response = sess.get(
            url,
            headers=headers,
            timeout=timeout,
            stream=stream,
            verify=self.config.verify_ssl,
            allow_redirects=True,
        )
        try:
            hops = len(getattr(response, "history", ()) or ())
            if hops:
                self._count("redirect_hops", hops)
        except Exception:
            pass
        return response

    def _notify_progress(
        self,
        progress_callback: Optional[Callable[[int, int], None]],
        completed: int,
        total: int,
    ) -> None:
        """Keep optional UI/reporting callbacks from interrupting a download."""
        if not progress_callback:
            return
        try:
            progress_callback(completed, total)
        except Exception as exc:
            self._print(f"[yellow]Progress listener error ignored: {exc}[/yellow]")

    @staticmethod
    def _notify_status(
        status_callback: Optional[Callable[[str], None]], name: str
    ) -> None:
        """Report a phase transition (e.g. MERGING / VERIFYING) to the queue.

        A failing callback must never interrupt the download, so errors are
        swallowed.
        """
        if not status_callback:
            return
        try:
            status_callback(name)
        except Exception:
            pass

    def _throttle(self, chunk_len: int, control=None) -> None:
        # Resolve the global limiter dynamically: enabling, disabling or
        # replacing the process-wide cap from settings while a transfer is
        # already active must take effect on the next chunk, not only on the
        # next download's controller.
        global_limiter = get_global_limiter()
        if global_limiter is not self._limiter:
            adopt = True
            if global_limiter is None:
                # Only treat a cleared global limiter as "disable my cap" when
                # this download's own config no longer asks for a cap.  A
                # different component/test carrying an uncapped config cannot
                # silently remove an active task's configured limit.
                try:
                    own_cap = int(getattr(self.config, "max_speed_bps", 0) or 0)
                except (TypeError, ValueError):
                    own_cap = 0
                adopt = own_cap <= 0
            if adopt:
                self._limiter = global_limiter
                opt = getattr(self, "_active_optimizer", None)
                if opt is not None:
                    try:
                        opt.set_speed_limited(
                            bool(global_limiter is not None and global_limiter.enabled)
                        )
                    except Exception:
                        pass
        # Use the effective limiter (possibly retained above against a
        # different config's uncapped sync).  Without this, a retained cap
        # would be skipped because local global_limiter was None.
        global_limiter = self._limiter
        task_limiter = self._task_limiter
        if global_limiter is None and task_limiter is None:
            return

        def _stop() -> bool:
            # Abort the throttle sleep when paused or cancelled so pause and
            # shutdown stay responsive even mid-throttle.
            if DownloadContext._cancel_event.is_set():
                return True
            if control is not None:
                return bool(control.paused or control.cancelled)
            return False

        # Both caps apply: the global one protects total bandwidth, the
        # per-task one slows this single transfer.  Consuming from the smaller
        # bucket first would starve the other, so always drain both.
        if global_limiter is not None:
            global_limiter.consume(chunk_len, should_stop=_stop)
        if task_limiter is not None:
            task_limiter.consume(chunk_len, should_stop=_stop)

    # ------------------------------------------------------------------ #
    # Per-task control helpers
    #
    # When a caller passes a ``control`` (a ``TaskControl``-like object with
    # ``cancelled`` / ``paused`` / ``wait_if_paused``), the download honours it
    # instead of the process-global ``DownloadContext``, giving every task an
    # isolated pause/cancel lifecycle.  With ``control=None`` the original
    # global behaviour (CLI / TUI) is preserved unchanged.
    # ------------------------------------------------------------------ #
    @staticmethod
    def _ctl_cancelled(control) -> bool:
        if control is not None:
            return bool(control.cancelled)
        return DownloadContext.is_cancelled()

    @staticmethod
    def _ctl_wait(control) -> bool:
        """Block while paused; return False when cancelled."""
        if control is not None:
            control.wait_if_paused()
            return not bool(control.cancelled)
        return DownloadContext.wait_if_paused()

    def _request_stopped(self, control) -> bool:
        return bool(
            DownloadContext._cancel_event.is_set()
            or self._ctl_cancelled(control)
        )

    def _acquire_request_slots(
        self,
        url: str,
        control=None,
        optimizer=None,
        slot_governor=None,
        meter=None,
    ) -> bool:
        """Wait for rate-limit gates, then acquire governor/budget/meter slots.

        Every wait happens *before* a slot is held (or after releasing slots) so
        a worker backing off from a 429 or waiting for a paused task never
        starves healthy queued ranges.  Returns ``True`` only when all requested
        slots are held; on cancellation/False no slot is held.
        """
        stop_fn = lambda: self._request_stopped(control)
        while True:
            if stop_fn():
                return False
            if not self._ctl_wait(control):
                return False
            # Shared origin cooldown (429).  The condition wait wakes on
            # cooldown extension and times out at expiry; no slot is held.
            try:
                gate_before = self._origin_limiter.gate_remaining(url)
            except Exception:
                gate_before = 0.0
            if gate_before > 0.0:
                self._count("origin_waits")
                self._count("origin_wait_ms", int(max(0.0, gate_before) * 1000.0))
            try:
                allowed = self._origin_limiter.wait_until_cooldown(
                    url, should_stop=stop_fn, poll=0.25
                )
            except Exception:
                allowed = True
            if not allowed or stop_fn():
                return False
            # Legacy/optimizer-local pause (kept compatible with standalone
            # optimizer tests and custom optimizers).
            if optimizer is not None:
                _pause_fn = getattr(optimizer, "server_pause_remaining", None)
                if _pause_fn is not None:
                    while True:
                        try:
                            pause_left = float(_pause_fn())
                        except Exception:
                            pause_left = 0.0
                        if pause_left <= 0.0:
                            break
                        if not _interruptible_sleep(min(pause_left, 0.25), control):
                            return False
                        if stop_fn():
                            return False

            governor_held = False
            budget_held = False
            meter_entered = False
            acquired = False
            sleep_for = 0.0
            try:
                if slot_governor is not None:
                    if not slot_governor.acquire(stop_fn):
                        return False
                    governor_held = True
                if not self._budget.acquire(stop_fn):
                    return False
                budget_held = True
                if meter is not None:
                    meter.enter()
                    meter_entered = True
                if stop_fn():
                    return False
                # Recheck both gates after slots exist and atomically claim the
                # staggered origin probe slot.  If not allowed yet, release all
                # slots in ``finally`` and sleep outside them below.
                try:
                    claim_wait = float(self._origin_limiter.claim_probe(url))
                except Exception:
                    claim_wait = 0.0
                opt_wait = 0.0
                if optimizer is not None:
                    _pause_fn = getattr(optimizer, "server_pause_remaining", None)
                    if _pause_fn is not None:
                        try:
                            opt_wait = max(0.0, float(_pause_fn()))
                        except Exception:
                            opt_wait = 0.0
                wait = max(claim_wait, opt_wait)
                if wait <= 0.0:
                    acquired = True
                    return True
                sleep_for = min(wait, 0.25)
            finally:
                if not acquired:
                    if meter_entered and meter is not None:
                        meter.exit()
                    if budget_held:
                        self._budget.release()
                    if governor_held and slot_governor is not None:
                        slot_governor.release()
            if sleep_for > 0.0:
                if not _interruptible_sleep(sleep_for, control):
                    return False

    @staticmethod
    def _exception_response_url(exc: BaseException, fallback_url: str) -> str:
        response = getattr(exc, "response", None)
        try:
            candidate = getattr(response, "url", None)
        except Exception:
            candidate = None
        return str(candidate or fallback_url)

    def _record_origin_rate_limit(
        self,
        url: str,
        exc: BaseException,
        status: Optional[int],
        retry_after: Optional[float],
    ) -> None:
        """Record a rate-limit response in the process-wide origin coordinator."""
        # The shared origin cooldown is specifically for HTTP 429 rate-limit
        # responses.  5xx/503 Retry-After is handled by the bounded per-part
        # retry delay; pausing every worker for a connection-limit 503 wave
        # created an 8 s regression on the local connection-limit scenario.
        if status != 429:
            return
        target = self._exception_response_url(exc, url)
        try:
            before = self._origin_limiter.state(target)
            before_deadline = before.cooldown_until if before is not None else 0.0
            remaining = self._origin_limiter.note_rate_limit(target, retry_after)
            self._count("origin_cooldowns")
            after = self._origin_limiter.state(target)
            after_deadline = after.cooldown_until if after is not None else 0.0
            if after_deadline > before_deadline + 0.05:
                origin = origin_key(target) or "origin"
                self._print(
                    f"[yellow]Origin rate limit (HTTP 429) for {origin}: "
                    f"pausing {remaining:.1f}s[/yellow]"
                )
        except Exception:
            pass

    def _record_failure_metrics(
        self,
        exc: BaseException,
        status: Optional[int],
        *,
        first_byte_seen: bool,
        will_retry: bool,
        stalled: bool = False,
    ) -> None:
        if status is None:
            if _is_timeout_like(exc):
                self._count("timeouts")
            else:
                self._count("connection_failures")
            if will_retry and first_byte_seen:
                self._count("range_retries")
                if stalled or _is_timeout_like(exc):
                    self._count("stall_resumes")
        elif will_retry:
            self._count("http_status_retries")
        if status == 429:
            self._count("rate_limit_responses")

    # ------------------------------------------------------------------ #
    # Part download
    # ------------------------------------------------------------------ #
    def download_part(
        self,
        url: str,
        part: DownloadPart,
        progress: Optional[Progress],
        task_id: Optional[int],
        ledger: ProgressLedger,
        speed_tracker: SpeedTracker,
        total_size: int,
        control=None,
        optimizer=None,
        range_state: Optional["_RangeState"] = None,
        entity_guard: Optional["_EntityGuard"] = None,
        meter: Optional[ConnectionMeter] = None,
        slot_governor=None,
        coordinator=None,
        tolerate_entity_conflict: bool = False,
    ) -> bool:
        """Download one byte-range part with retry, rate-limiting, and perf-optimised progress.

        Hot-path optimisations
        ----------------------
        *   **Lock-free cancellation** — ``DownloadContext._cancel_event.is_set()``
            instead of ``is_cancelled()`` (which acquired a class-level mutex).
        *   **Single progress source** — bytes go to a
            :class:`core.progress.ProgressLedger`, which coalesces delivery and
            guarantees the sink never sees a decreasing counter.  The old
            per-part local accumulator plus a shared dict could deliver values
            out of order, which the task layer misread as a restart.
        *   **Redundant Content-Type check** — reserved for the *first* attempt
            only; subsequent retries skip it because the probe already validated
            the response type.

        When *range_state* is supplied and the server turns out not to honour
        the requested range, the part aborts **before** reading a single body
        byte and records that on the shared state.  Silently consuming a
        full-body ``200`` here is what used to make an N-part download transfer
        the whole file N times over.
        """
        max_retries = max(1, self.config.max_retries)
        # Read in bounded slices: the read size *is* the progress granularity
        # (iter_content blocks until it has n bytes), so a 4 MB chunk made a
        # slow link report nothing for tens of seconds and then jump.
        chunk_size = min(self.config.chunk_size, _READ_SLICE)
        cancel_event = DownloadContext._cancel_event
        startup_attempts = max(
            1,
            min(max_retries, self.config.startup_max_attempts, _STARTUP_MAX_ATTEMPTS),
        )
        # Wall-clock cap for the whole pre-first-byte phase (all attempts).
        startup_deadline = time.monotonic() + self._startup_budget()
        first_byte_seen = False
        next_retry_delay = 0.0

        for attempt in range(1, max_retries + 1):
            if cancel_event.is_set() or self._ctl_cancelled(control):
                return False
            if range_state is not None and range_state.unusable:
                # Another part already proved the byte-range plan unusable.
                # Stop before spending a request (and a full-body response)
                # confirming it.
                return False
            if not self._ctl_wait(control):
                return False
            if next_retry_delay > 0.0:
                # Retry backoff runs between attempts, after the previous
                # attempt's finally released the governor/budget/meter slots,
                # so a sleeping retry never starves healthy queued ranges.
                delay = next_retry_delay
                next_retry_delay = 0.0
                if not _interruptible_sleep(delay, control):
                    return False

            if part.is_complete:
                part.done = True
                return True

            existing = part.downloaded_size
            range_start = part.start + existing
            if range_start > part.end:
                part.done = True
                return True

            headers = build_browser_headers(
                url,
                self.config.user_agent,
                range_header=f"bytes={range_start}-{part.end}",
                accept="*/*",
                omit_referer=self.session.should_omit_referer(url),
            )
            headers["Sec-Fetch-Dest"] = "empty"
            headers["Sec-Fetch-Mode"] = "no-cors"
            headers["Sec-Fetch-Site"] = "same-origin"
            headers.pop("Sec-Fetch-User", None)
            headers.pop("Upgrade-Insecure-Requests", None)

            # Wait for shared origin cooldowns/pauses and acquire the governor
            # + budget + meter slots only after those waits.  Gate/queue time is
            # excluded from the network startup budget.  The finally below
            # releases every acquired slot before any retry sleep.
            watchdog_reason = ""
            _slots_started = time.monotonic()
            if not self._acquire_request_slots(
                url, control, optimizer=optimizer,
                slot_governor=slot_governor, meter=meter,
            ):
                return False
            startup_deadline += max(0.0, time.monotonic() - _slots_started)
            try:
                timeouts = self._startup_timeouts(first_byte_seen, startup_deadline)
                if timeouts is None:
                    self.last_error = (
                        "Server accepted the connection but sent no data within "
                        f"{self._startup_budget():.0f}s. It may be down, "
                        "rate-limiting, or waiting for a browser session."
                    )
                    self._print(f"[red]{self.last_error}[/red]")
                    log.warning(
                        "TIMELINE %s gave up waiting for a first byte (%s)",
                        self._timeline.summary() if self._timeline else "",
                        redact_secrets(url),
                    )
                    return False
                # Keep every attempt of this transfer on one session/pool.
                # Switching to a second pool after first byte used to split
                # sockets between probe_session and session; retries and
                # post-transfer verification then reopened fresh TLS
                # connections instead of reusing the warm range sockets.
                with self.smart_request(url, headers=headers, stream=True,
                                        timeout=timeouts,
                                        session=self.session.probe_session) as response:
                    if not getattr(self, "_observed_final_url", "") and getattr(response, "url", ""):
                        self._observed_final_url = str(response.url)
                    if self._timeline is not None and not first_byte_seen:
                        self._timeline.mark("headers")
                    if response.status_code == 416:
                        if range_state is not None:
                            range_state.mark_unusable()
                            self._print(
                                "[yellow]? Server rejected the requested byte "
                                "range (HTTP 416) - restarting as a single "
                                "stream.[/yellow]"
                            )
                            return False
                        raise requests.HTTPError(
                            "HTTP 416 Range Not Satisfiable", response=response
                        )
                    if response.status_code not in (200, 206):
                        raise requests.HTTPError(
                            f"HTTP {response.status_code}",
                            response=response,
                        )

                    # The resource must still be the one this transfer started
                    # on.  A publisher that replaces a file mid-download keeps
                    # the same URL and often the same length, so the validator
                    # is the only signal that the bytes changed underneath us.
                    if entity_guard is not None and not entity_guard.observe(
                        response.headers,
                        final_url=getattr(response, "url", None),
                    ):
                        if tolerate_entity_conflict:
                            # A trusted expected checksum is verified against
                            # the completed file; the final hash, not metadata,
                            # decides whether mixed responses are acceptable.
                            pass
                        else:
                            if range_state is not None:
                                range_state.mark_unusable()
                            self._print(
                                "[yellow]? The file changed on the server during the "
                                "download - restarting from scratch rather than mixing "
                                "two versions.[/yellow]"
                            )
                            return False

                    # Reject an HTML interstitial on every attempt: a token can
                    # expire after the probe and a retry must not write HTML
                    # into a range that claims to be file bytes.
                    ct = response.headers.get("Content-Type", "")
                    if is_html_error_response(ct, ""):
                        raise requests.HTTPError(
                            "server returned an HTML page instead of the file",
                            response=response,
                        )

                    bytes_remaining = part.end - range_start + 1

                    # ---- Range honesty ------------------------------------
                    # A request counts as "ranged" unless it asks for the whole
                    # entity, so a single-part plan against a server without
                    # range support is not flagged here.
                    ranged_request = range_start > 0 or part.end < total_size - 1

                    if ranged_request and response.status_code == 200:
                        # The server ignored Range and is sending the whole body
                        # from byte 0.  Writing it here would land the wrong
                        # bytes at the wrong offset, and the old skip-and-trim
                        # fallback made EVERY part pull the entire file — an
                        # N-part download cost N× the bandwidth.  Record the
                        # verdict so the orchestrator can restart this transfer
                        # as a single stream, and stop before reading a byte.
                        if range_state is not None:
                            range_state.mark_unusable()
                        return False

                    if response.status_code == 206:
                        # A ranged response is only meaningful for the identity
                        # representation: transparent decoding of a compressed
                        # 206 would shift every byte offset and corrupt the range.
                        encoding = (
                            response.headers.get("Content-Encoding") or ""
                        ).strip().lower()
                        if encoding not in ("", "identity", "none"):
                            if range_state is not None:
                                range_state.mark_unusable()
                            self._print(
                                "[yellow]⚠ Part "
                                f"{part.index}: compressed 206 response "
                                f"(Content-Encoding: {encoding}) - restarting "
                                "as a single stream.[/yellow]"
                            )
                            return False
                        # ---- Prove these bytes belong at this offset ------
                        # A 206 is only meaningful if it says *which* bytes it
                        # is carrying.  Without this check a server (or an
                        # intermediary cache) that answers every range from
                        # byte 0 produced a file of exactly the right length
                        # built from the same leading bytes repeated once per
                        # part: the download reported success, the size looked
                        # right, and the media file was unplayable past the
                        # first segment.
                        span = _content_range_span(
                            response.headers.get("Content-Range", "")
                        )
                        if span is None:
                            if range_state is not None:
                                range_state.mark_unusable()
                            self._print(
                                f"[yellow]⚠ Part {part.index}: 206 without a usable "
                                "Content-Range — restarting as a single stream."
                                "[/yellow]"
                            )
                            return False

                        cr_start, cr_end, cr_total = span
                        if cr_start != range_start:
                            if range_state is not None:
                                range_state.mark_unusable()
                            self._print(
                                f"[yellow]⚠ Part {part.index}: asked for byte "
                                f"{range_start}, server sent {cr_start} — "
                                "restarting as a single stream.[/yellow]"
                            )
                            return False

                        if cr_total and cr_total != total_size:
                            # The entity changed size between the probe and the
                            # transfer, so the planned offsets no longer
                            # describe it.  Rebuilding the plan is the only safe
                            # answer.
                            if range_state is not None:
                                range_state.mark_unusable()
                            return False

                        # The announced body length must match the span it
                        # just declared.  A mismatch means the connection is
                        # going to be short (or padded) — either way the part
                        # cannot be trusted to fill its range exactly.
                        declared = response.headers.get("Content-Length")
                        if declared is not None:
                            try:
                                declared_len = int(declared)
                            except (TypeError, ValueError):
                                declared_len = -1
                            if declared_len != cr_end - cr_start + 1:
                                if range_state is not None:
                                    range_state.mark_unusable()
                                self._print(
                                    f"[yellow]⚠ Part {part.index}: Content-Length "
                                    f"{declared_len} does not match the declared "
                                    f"range {cr_start}-{cr_end} — restarting as a "
                                    "single stream.[/yellow]"
                                )
                                return False

                        range_ok, range_error = _validate_ranged_response(
                            response, range_start, part.end, total_size
                        )
                        if not range_ok:
                            if range_state is not None:
                                range_state.mark_unusable()
                            self._print(
                                f"[yellow]? Part {part.index}: {range_error} - "
                                "restarting as a single stream.[/yellow]"
                            )
                            return False

                    if part.shared:
                        # Direct layout: write this range at its absolute
                        # offset in the destination.  The file is opened once
                        # per worker (not per chunk); several workers can hold
                        # independent handles on disjoint ranges safely on
                        # Windows because each write is explicitly positioned.
                        dest_mode = "r+b" if part.path.exists() else "w+b"
                        dest = open(
                            part.path, dest_mode, buffering=_PART_WRITE_BUFFER
                        )
                        dest.seek(range_start)
                    else:
                        mode = (
                            "wb"
                            if existing == 0 and range_start == part.start
                            else "ab"
                        )
                        dest = open(part.path, mode, buffering=_PART_WRITE_BUFFER)

                    live = None
                    watchdog_reason = ""
                    with dest:
                        if coordinator is not None:
                            live = coordinator.begin_attempt(part, response)
                        try:
                            if part.shared:
                                # -- direct shared range: fragment reads, batched durable writes --
                                pending = bytearray()
                                last_flush = time.monotonic()
                                next_limiter_poll = 0.0
                                try:
                                    declared_body_len = int(
                                        response.headers.get("Content-Length", "-1")
                                    )
                                except (TypeError, ValueError):
                                    declared_body_len = -1
                                response_encoding = (
                                    response.headers.get("Content-Encoding") or ""
                                ).strip().lower()
                                identity_response = response_encoding in (
                                    "", "identity", "none"
                                )
                                fragments_received = 0
                                throttle_active = bool(
                                    self._limiter is not None
                                    or self._task_limiter is not None
                                    or int(getattr(self.config, "max_speed_bps", 0) or 0) > 0
                                )

                                def _flush_shared() -> bool:
                                    nonlocal pending, last_flush
                                    if not pending:
                                        return True
                                    data = pending
                                    pending = bytearray()
                                    with part.lock:
                                        allowed = part.end - (part.start + part.written) + 1
                                        if allowed <= 0:
                                            return False
                                        if len(data) > allowed:
                                            data = data[:allowed]
                                        chunk_len = len(data)
                                        if chunk_len <= 0:
                                            return False
                                        write_started = time.monotonic()
                                        dest.write(data)
                                        # Flush before advancing the authoritative
                                        # shared-file prefix: checkpoint state must never
                                        # claim bytes still sitting in Python's user-
                                        # space write buffer after a crash.
                                        dest.flush()
                                        part.advance(chunk_len)
                                        write_elapsed = time.monotonic() - write_started
                                    if write_elapsed > 0.25:
                                        self._disk_slow_until = time.monotonic() + 2.0
                                    ledger.add(chunk_len)
                                    speed_tracker.add(chunk_len)
                                    if progress is not None and task_id is not None:
                                        progress.update(task_id, advance=chunk_len)
                                    last_flush = time.monotonic()
                                    return True

                                for fragment in _iter_response_fragments(
                                    response, chunk_size
                                ):
                                    if cancel_event.is_set() or self._ctl_cancelled(control):
                                        return False
                                    if live is not None and live.abort_reason:
                                        break

                                    # Pause barrier #1: stop at this fragment boundary.
                                    if not self._ctl_wait(control):
                                        return False
                                    if not fragment:
                                        continue
                                    fragments_received += len(fragment)

                                    # Keep room in the bounded buffer; flush before
                                    # receiving when the pending batch already covers
                                    # what remains of this range.
                                    with part.lock:
                                        allowed = part.end - (part.start + part.written) + 1
                                    if allowed <= 0:
                                        break
                                    if len(pending) >= allowed:
                                        if not _flush_shared():
                                            break
                                        with part.lock:
                                            allowed = part.end - (part.start + part.written) + 1
                                        if allowed <= 0:
                                            break
                                    room = allowed - len(pending)
                                    if room <= 0:
                                        break
                                    take = len(fragment) if len(fragment) <= room else room
                                    view = (
                                        fragment if take == len(fragment)
                                        else memoryview(fragment)[:take]
                                    )

                                    throttled = False
                                    if throttle_active:
                                        self._throttle(take, control)
                                        throttled = True
                                    else:
                                        now_poll = time.monotonic()
                                        if now_poll >= next_limiter_poll:
                                            next_limiter_poll = now_poll + 0.25
                                            need_throttle = bool(
                                                self._limiter is not None
                                                or self._task_limiter is not None
                                                or int(getattr(self.config, "max_speed_bps", 0) or 0) > 0
                                            )
                                            gl = get_global_limiter()
                                            if need_throttle or gl is not None:
                                                # Adopt a runtime/global cap and
                                                # re-check task/config caps.
                                                self._throttle(0, control)
                                                throttle_active = bool(
                                                    self._limiter is not None
                                                    or self._task_limiter is not None
                                                    or int(getattr(self.config, "max_speed_bps", 0) or 0) > 0
                                                )
                                                if throttle_active:
                                                    self._throttle(take, control)
                                                    throttled = True
                                    if throttled:
                                        # A throttled sleep may have spanned a pause,
                                        # cancel or suffix split; revalidate before
                                        # buffering/writing.
                                        if not self._ctl_wait(control):
                                            return False
                                        if live is not None and live.abort_reason:
                                            break
                                        with part.lock:
                                            allowed = part.end - (part.start + part.written) + 1
                                        if allowed <= 0:
                                            break
                                        room = allowed - len(pending)
                                        if room <= 0:
                                            if not _flush_shared():
                                                break
                                            with part.lock:
                                                allowed = part.end - (part.start + part.written) + 1
                                            if allowed <= 0:
                                                break
                                            room = allowed - len(pending)
                                            if room <= 0:
                                                break
                                        if len(view) > room:
                                            view = memoryview(view)[:room]
                                            take = len(view)

                                    if not first_byte_seen:
                                        first_byte_seen = True
                                        # Body has started: drop the socket to the stall
                                        # timeout so a silent connection is abandoned in
                                        # seconds, and announce first byte to listeners.
                                        self._tighten_read_timeout(
                                            response, self._startup_timeouts(True, None)[1]
                                        )
                                        self._fire_first_byte()

                                    pending.extend(view)
                                    if live is not None:
                                        live.note_progress(take)
                                    if (
                                        len(pending) >= _PART_WRITE_BATCH
                                        or time.monotonic() - last_flush >= _PART_FLUSH_INTERVAL
                                    ):
                                        if not _flush_shared():
                                            break
                                        if part.is_complete:
                                            break
                                    if len(pending) >= allowed:
                                        break
                                # Persist whatever was received before EOF/abort.
                                _flush_shared()
                                # A fully-consumed identity response is healthy
                                # for keep-alive reuse.  ``requests`` only sets
                                # _content_consumed inside iter_content(); the
                                # read1 path bypasses it, so without this the
                                # context manager would close the socket instead
                                # of returning it to the pool (new TLS per part,
                                # cold seam probe, higher CPU).
                                if (
                                    identity_response
                                    and declared_body_len > 0
                                    and fragments_received == declared_body_len
                                    and part.is_complete
                                    and not (live is not None and live.abort_reason)
                                ):
                                    try:
                                        response._content_consumed = True
                                    except Exception:
                                        pass
                                if (
                                    not part.is_complete
                                    and not (live is not None and live.abort_reason)
                                ):
                                    raise requests.ConnectionError(
                                        "connection closed before the requested range "
                                        "was complete"
                                    )
                            else:
                                for raw_chunk in response.iter_content(chunk_size):
                                    if cancel_event.is_set() or self._ctl_cancelled(control):
                                        return False
                                    if live is not None and live.abort_reason:
                                        break
                                    if not self._ctl_wait(control):
                                        return False
                                    if not raw_chunk:
                                        continue
                                    if len(raw_chunk) > bytes_remaining:
                                        raw_chunk = memoryview(raw_chunk)[:bytes_remaining]
                                    self._throttle(len(raw_chunk), control)
                                    if not self._ctl_wait(control):
                                        return False
                                    if live is not None and live.abort_reason:
                                        break
                                    chunk_len = len(raw_chunk)
                                    write_started = time.monotonic()
                                    dest.write(raw_chunk)
                                    if time.monotonic() - write_started > 0.25:
                                        self._disk_slow_until = time.monotonic() + 2.0
                                    if live is not None:
                                        live.note_progress(chunk_len)
                                    if not first_byte_seen:
                                        first_byte_seen = True
                                        self._tighten_read_timeout(
                                            response, self._startup_timeouts(True, None)[1]
                                        )
                                        self._fire_first_byte()
                                    bytes_remaining -= chunk_len
                                    ledger.add(chunk_len)
                                    speed_tracker.add(chunk_len)
                                    if progress is not None and task_id is not None:
                                        progress.update(task_id, advance=chunk_len)
                                    if bytes_remaining <= 0:
                                        break
                                if (
                                    not part.is_complete
                                    and not (live is not None and live.abort_reason)
                                ):
                                    raise requests.ConnectionError(
                                        "connection closed before the requested range "
                                        "was complete"
                                    )
                        finally:
                            if live is not None:
                                watchdog_reason = live.abort_reason or ""
                                coordinator.end_attempt(live)
                                live = None
                    if watchdog_reason and not part.is_complete:
                        raise requests.ConnectionError(
                            f"transfer aborted by watchdog: {watchdog_reason}"
                        )

                if part.is_complete:
                    part.done = True
                    return True

            except (requests.RequestException, OSError, ConnectionError) as exc:
                if watchdog_reason == "cancel":
                    return False
                if (
                    watchdog_reason
                    and range_state is not None
                    and range_state.unusable
                ):
                    # The range plan was already abandoned (entity change,
                    # bad range or 416).  Stop immediately without counting a
                    # synthetic watchdog failure or retrying a dead plan.
                    return False
                if watchdog_reason:
                    # The watchdog aborted this socket on purpose (stalled or
                    # far slower than its peers, or its suffix was stolen).
                    # Resume from the flushed offset without penalising the
                    # optimizer's connection count.
                    if part.is_complete:
                        part.done = True
                        return True
                    self._count("watchdog_aborts")
                    if watchdog_reason == "slow":
                        self._count("slow_sheds")
                    elif watchdog_reason == "stall":
                        self._count("stall_resumes")
                    if attempt < max_retries and not (
                        cancel_event.is_set() or self._ctl_cancelled(control)
                    ):
                        next_retry_delay = (
                            0.2 if watchdog_reason == "slow" else _STALL_RETRY_DELAY
                        )
                        continue
                    self.last_error = (
                        "Connection remained unusably slow or stalled; "
                        "retries exhausted."
                    )
                    self._print(f"[red]Part {part.index}: {self.last_error}")
                    return False
                retryable, status = _is_retryable_exception(exc)
                try:
                    _retry_after = _retry_after_seconds(exc)
                except Exception:
                    _retry_after = None
                # A 401/403 on a request that carried a Referer may be *caused*
                # by that Referer: some servers reject any request bearing one
                # while answering the identical request without it.  Disprove it
                # once per host, immediately and without spending the retry
                # ladder - the attempt counter still advances, so this can never
                # loop.
                if (
                    status in (401, 403)
                    and not self.session.should_omit_referer(url)
                    and self.session.mark_no_referer(url)
                ):
                    self._print(
                        "[yellow]Server rejected the request while a Referer "
                        "was sent; retrying without one.[/yellow]"
                    )
                    continue
                # Record a rate-limit response in the shared process-wide
                # coordinator before any retry decision so every download and
                # probe targeting this origin observes the same cooldown.
                self._record_origin_rate_limit(url, exc, status, _retry_after)
                stalled = first_byte_seen and _is_timeout_like(exc)
                transport_resume = first_byte_seen and status is None
                will_retry = bool(
                    retryable
                    and attempt < max_retries
                    and (first_byte_seen or attempt < startup_attempts)
                )
                self._record_failure_metrics(
                    exc, status, first_byte_seen=first_byte_seen,
                    will_retry=will_retry, stalled=stalled,
                )
                # Every retry - stall, reset, timeout - is evidence that the
                # sockets this plan holds are not being served.  The controller
                # halves on a storm; a stable-but-slow link never collapses, so
                # this is the only signal that can shrink the plan there.
                # Explicit HTTP error statuses are already handled by
                # on_server_error() below; counting the same rejection twice
                # (once as a status wave and once as a retry) quartered
                # concurrency on a server that merely limits connections.
                if optimizer is not None and status is None:
                    try:
                        optimizer.note_retry()
                    except Exception:  # pragma: no cover
                        pass
                # Every byte the ledger counted is already in the part file (the
                # handle closes on the way out) and the retry resumes from it,
                # so there is nothing to reconcile here any more - the old
                # "flush the local tail" step existed only because the counter
                # was batched in user space.
                #
                # A read timeout *after* the first byte means the connection
                # went silent: the server is not rejecting us, so this is not a
                # reason to halve concurrency (which on_server_error does for
                # status codes and refusals).  The same is true of a socket
                # reset / truncated body after useful bytes have already been
                # written: resume from the offset on disk without punishing
                # the whole download's connection count or sleeping the
                # rejection ladder.
                # Pre-first-byte socket resets/refusals are transport faults on
                # one connection, not proof that the server rejects the whole
                # plan.  They already feed note_retry() above (a retry storm
                # still shrinks concurrency); halving every healthy connection
                # for one failed socket caused 4->2 collapses on real WAN
                # resets.  Explicit HTTP statuses still drive on_server_error.
                if optimizer is not None and status is not None and not stalled and not transport_resume:
                    try:
                        optimizer.on_server_error(status, retry_after=_retry_after)
                    except TypeError:
                        try:
                            optimizer.on_server_error(status)
                        except Exception:
                            pass
                    except Exception:
                        pass
                # Pre-first-byte attempts are capped: a server that never
                # delivers a byte within the startup budget should fail fast
                # instead of retrying for minutes.
                if not will_retry:
                    detail = f" (HTTP {status})" if status else ""
                    self.last_error = friendly_error_message(
                        exc, status, will_retry=False
                    )
                    # Diagnostics name the exact range and the attempt budget,
                    # so a failure report is actionable rather than "part
                    # failed".  URL query strings are redacted: a signed link's
                    # authorisation lives there and must not reach the log.
                    self._print(
                        f"[red]Part {part.index} "
                        f"(bytes {range_start}-{part.end}, "
                        f"attempt {attempt}/{max_retries}){detail} failed: "
                        f"{redact_secrets(str(exc))}"
                    )
                    return False
                delay = _retry_delay(
                    attempt,
                    self.config,
                    status,
                    started=first_byte_seen,
                    retry_after=_retry_after,
                )
                if stalled:
                    # A silent socket is a transport hiccup, not a rejection:
                    # do not walk the exponential ladder, and say what happened
                    # so a user who sees a dip understands it.
                    delay = min(delay, _STALL_RETRY_DELAY)
                    self._print(
                        f"[yellow]Part {part.index}: no data for "
                        f"{self._startup_timeouts(True, None)[1]:.0f}s - "
                        f"resuming from byte {part.start + part.downloaded_size}"
                        "[/yellow]"
                    )
                elif transport_resume:
                    # Connection reset / truncated body after data landed:
                    # resume promptly from the bytes already written.
                    delay = min(
                        delay,
                        _RESUME_RETRY_BASE * (2 ** min(attempt - 1, 2)),
                    )
                    self._print(
                        f"[yellow]Part {part.index}: connection lost - "
                        f"resuming from byte {part.start + part.downloaded_size}"
                        "[/yellow]"
                    )
                if not first_byte_seen:
                    # No body byte yet: these attempts are cheap, so never sleep
                    # the exponential ladder's long tail and never sleep past the
                    # phase budget.
                    delay = min(delay, _STARTUP_MAX_BACKOFF)
                    if time.monotonic() + delay > startup_deadline:
                        self.last_error = (
                            "Server accepted the connection but sent no data within "
                            f"{self._startup_budget():.0f}s. It may be down, "
                            "rate-limiting, or waiting for a browser session."
                        )
                        self._print(f"[red]{self.last_error}[/red]")
                        return False
                # Defer the sleep until after this block's ``finally`` has
                # released the connection/meter/budget slots (``continue``
                # executes finally before the next loop iteration begins).
                next_retry_delay = delay
                continue
            finally:
                if meter is not None:
                    meter.exit()
                self._budget.release()
                if slot_governor is not None:
                    slot_governor.release()

        return False

    def _monitor_transfer(self, coordinator, control, probe_latency_s: float) -> None:
        """Run one watchdog tick for active direct-layout attempts."""
        if self._ctl_cancelled(control):
            return
        try:
            if control is not None and bool(getattr(control, "paused", False)):
                return
        except Exception:
            pass
        # A deliberate bandwidth cap sleeps workers between chunks; those
        # pauses are not network stalls.
        gl = getattr(self, "_limiter", None)
        tl = getattr(self, "_task_limiter", None)
        if (gl is not None and getattr(gl, "enabled", False)) or (
            tl is not None and getattr(tl, "enabled", False)
        ):
            return
        try:
            stall_cap = float(getattr(self.config, "stall_timeout", 20.0) or 20.0)
        except (TypeError, ValueError):
            stall_cap = 20.0
        stall_abort = min(4.0, max(1.5, stall_cap))
        try:
            lat = float(probe_latency_s or 0.0)
        except (TypeError, ValueError):
            lat = 0.0
        if lat > 0.0:
            stall_abort = max(stall_abort, min(6.0, lat * 1.5))
        coordinator.monitor_tick(
            stall_abort_s=stall_abort,
            probe_latency_s=lat,
            disk_slow_until=float(getattr(self, "_disk_slow_until", 0.0) or 0.0),
            shed_enabled=True,
        )

    # ------------------------------------------------------------------ #
    # Single-thread download
    # ------------------------------------------------------------------ #
    def single_thread_download(
        self,
        url: str,
        file_path: Path,
        ledger: ProgressLedger,
        control=None,
        meter: Optional[ConnectionMeter] = None,
        verify_checksum: bool = False,
        expected_hash: str = "",
        expected_size: int = 0,
    ) -> bool:
        tmp_path = file_path.with_suffix(file_path.suffix + self.config.temp_extension)
        state_path = file_path.with_suffix(
            file_path.suffix + self.config.state_extension
        )
        state_mgr = DownloadState(state_path)
        speed_tracker = SpeedTracker(
            window_size=self.config.speed_window_size,
            sample_interval=self.config.speed_sample_interval,
        )
        max_retries = max(1, self.config.max_retries)
        cancel_event = DownloadContext._cancel_event
        chunk_size = min(self.config.chunk_size, _READ_SLICE)
        startup_attempts = max(
            1,
            min(max_retries, self.config.startup_max_attempts, _STARTUP_MAX_ATTEMPTS),
        )
        startup_deadline = time.monotonic() + self._startup_budget()
        first_byte_seen = False
        next_retry_delay = 0.0
        known_total = 0

        # ---- Validate an existing temp prefix and its identity sidecar ----
        # The .tmp file alone has no provenance: a stale partial from an older
        # version must never be spliced with a newer response.  Only a matching
        # layout="single" sidecar makes the prefix eligible, and when a strong
        # ETag does not prove identity the overlapping bytes are checked
        # against the server before a single byte is appended.
        loaded_single = None
        try:
            if state_path.exists():
                loaded_single = state_mgr.load()
            if tmp_path.exists():
                tmp_size = tmp_path.stat().st_size
                compatible = bool(
                    loaded_single is not None
                    and loaded_single.layout == "single"
                    and loaded_single.url == url
                    and not (expected_size and tmp_size > expected_size)
                    and not (
                        loaded_single.total_size
                        and expected_size
                        and loaded_single.total_size != expected_size
                    )
                )
                if not compatible or (expected_size and tmp_size >= expected_size):
                    tmp_path.unlink(missing_ok=True)
                    state_mgr.delete()
                    loaded_single = None
            elif state_path.exists():
                state_mgr.delete()
                loaded_single = None
        except OSError:
            loaded_single = None

        guard = _EntityGuard(
            etag=loaded_single.etag if loaded_single is not None else "",
            last_modified=(
                loaded_single.last_modified if loaded_single is not None else ""
            ),
        )
        preflight_verified_size = 0
        if (
            loaded_single is not None
            and tmp_path.exists()
            and tmp_path.stat().st_size > 0
        ):
            try:
                prefix_size = tmp_path.stat().st_size
            except OSError:
                prefix_size = 0
            identity_proven = False
            discard_prefix = False
            if prefix_size > 0 and (
                loaded_single.etag or loaded_single.last_modified
            ):
                current_etag, current_modified = self._fetch_validators(url)
                if loaded_single.final_url and getattr(
                    self, "_last_validator_final_url", ""
                ):
                    if origin_key(self._last_validator_final_url) != origin_key(
                        loaded_single.final_url
                    ):
                        discard_prefix = True
                verdict = _resume_validator_verdict(
                    loaded_single.etag,
                    loaded_single.last_modified,
                    current_etag,
                    current_modified,
                )
                if verdict == "conflict":
                    discard_prefix = True
                elif verdict == "strong" and not discard_prefix:
                    identity_proven = True
            elif prefix_size > 0 and loaded_single.final_url:
                self._fetch_validators(url)
                if getattr(self, "_last_validator_final_url", ""):
                    if origin_key(self._last_validator_final_url) != origin_key(
                        loaded_single.final_url
                    ):
                        discard_prefix = True
            if prefix_size > 0 and not identity_proven and not discard_prefix:
                overlap_ok, overlap_reason = self._verify_tmp_overlap(
                    url,
                    tmp_path,
                    prefix_size,
                    expected_size or int(loaded_single.total_size or 0),
                )
                if not overlap_ok:
                    discard_prefix = True
                    self._print(
                        "[yellow]? Existing single-stream partial data could not "
                        f"be proven identical ({overlap_reason}) - discarding it "
                        "and starting over.[/yellow]"
                    )
                else:
                    preflight_verified_size = prefix_size
            if discard_prefix:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                state_mgr.delete()
                loaded_single = None
                guard = _EntityGuard()
                preflight_verified_size = 0

        for attempt in range(1, max_retries + 1):
            if cancel_event.is_set() or self._ctl_cancelled(control):
                return False
            if not self._ctl_wait(control):
                return False
            if next_retry_delay > 0.0:
                delay = next_retry_delay
                next_retry_delay = 0.0
                if not _interruptible_sleep(delay, control):
                    return False

            try:
                resume_from = tmp_path.stat().st_size if tmp_path.exists() else 0
            except OSError:
                resume_from = 0
            if expected_size > 0 and resume_from >= expected_size:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                state_mgr.delete()
                guard = _EntityGuard()
                known_total = 0
                resume_from = 0
            range_header = f"bytes={resume_from}-" if resume_from > 0 else None
            headers = build_browser_headers(
                url,
                self.config.user_agent,
                range_header=range_header,
                accept="*/*",
                omit_referer=self.session.should_omit_referer(url),
            )

            _slots_started = time.monotonic()
            if not self._acquire_request_slots(
                url, control, optimizer=None,
                slot_governor=None, meter=meter,
            ):
                return False
            startup_deadline += max(0.0, time.monotonic() - _slots_started)
            try:
                timeouts = self._startup_timeouts(first_byte_seen, startup_deadline)
                if timeouts is None:
                    self.last_error = (
                        "Server accepted the connection but sent no data within "
                        f"{self._startup_budget():.0f}s. It may be down, "
                        "rate-limiting, or waiting for a browser session."
                    )
                    self._print(f"[red]{self.last_error}[/red]")
                    log.warning(
                        "TIMELINE %s gave up waiting for a first byte (%s)",
                        self._timeline.summary() if self._timeline else "",
                    )
                    return False
                # See download_part: a single session/pool for the entire
                # transfer keeps retries and follow-up requests on warm
                # keep-alive connections.
                with self.smart_request(url, headers=headers, stream=True,
                                        timeout=timeouts,
                                        session=self.session.probe_session) as response:
                    if self._timeline is not None and not first_byte_seen:
                        self._timeline.mark("headers")
                    if response.status_code == 416 and resume_from > 0:
                        try:
                            tmp_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        state_mgr.delete()
                        ledger.reset(0, 0)
                        guard = _EntityGuard()
                        known_total = 0
                        self._print(
                            "[yellow]? Server rejected the resume range "
                            "(HTTP 416) - restarting from zero.[/yellow]"
                        )
                        raise requests.ConnectionError(
                            "HTTP 416 for resume range; restarting from zero"
                        )
                    if response.status_code not in (200, 206):
                        response.raise_for_status()

                    ct = response.headers.get("Content-Type", "")
                    if is_html_error_response(ct, ""):
                        raise requests.HTTPError(
                            "server returned an HTML page instead of the file",
                            response=response,
                        )

                    # The remote resource must stay the same object across
                    # retries; never append bytes from a replaced file.
                    if not guard.observe(
                        response.headers,
                        final_url=getattr(response, "url", None),
                    ):
                        try:
                            tmp_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        state_mgr.delete()
                        ledger.reset(0, 0)
                        guard = _EntityGuard()
                        known_total = 0
                        resume_from = 0
                        self._print(
                            "[yellow]? The file changed on the server during "
                            "the download - restarting from zero.[/yellow]"
                        )
                        raise requests.ConnectionError(
                            "remote file changed during download; restarting"
                        )

                    encoding = (
                        response.headers.get("Content-Encoding") or ""
                    ).strip().lower()
                    identity_encoded = encoding in ("", "identity", "none")

                    total = 0
                    if response.status_code == 206:
                        if not identity_encoded:
                            try:
                                tmp_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                            state_mgr.delete()
                            try:
                                tmp_path.touch(exist_ok=True)
                            except OSError:
                                pass
                            ledger.reset(0, 0)
                            guard = _EntityGuard()
                            known_total = 0
                            resume_from = 0
                            self._print(
                                "[yellow]? Compressed ranged response cannot be "
                                "safely resumed - restarting without Range."
                                "[/yellow]"
                            )
                            raise requests.ConnectionError(
                                "compressed ranged response; restarting"
                            )
                        span = _content_range_span(
                            response.headers.get("Content-Range", "")
                        )
                        if span is None or span[0] != resume_from:
                            try:
                                tmp_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                            state_mgr.delete()
                            try:
                                tmp_path.touch(exist_ok=True)
                            except OSError:
                                pass
                            ledger.reset(0, 0)
                            guard = _EntityGuard()
                            known_total = 0
                            resume_from = 0
                            self._print(
                                "[yellow]? Server returned an unexpected range "
                                "for a single-stream resume - restarting from "
                                "zero.[/yellow]"
                            )
                            raise requests.ConnectionError(
                                "server returned an unexpected range start"
                            )
                        cr_start, cr_end, cr_total = span
                        declared_len = response.headers.get("Content-Length")
                        if declared_len is not None:
                            try:
                                declared_int = int(declared_len)
                            except (TypeError, ValueError):
                                declared_int = -1
                            if declared_int != cr_end - cr_start + 1:
                                try:
                                    tmp_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                                state_mgr.delete()
                                ledger.reset(0, 0)
                                guard = _EntityGuard()
                                known_total = 0
                                resume_from = 0
                                raise requests.ConnectionError(
                                    "206 Content-Length does not match Content-Range"
                                )
                        if cr_total > 0:
                            if cr_end >= cr_total:
                                try:
                                    tmp_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                                state_mgr.delete()
                                ledger.reset(0, 0)
                                guard = _EntityGuard()
                                known_total = 0
                                resume_from = 0
                                raise requests.ConnectionError(
                                    "206 range exceeds declared total"
                                )
                            total = cr_total
                        else:
                            try:
                                total = int(response.headers.get("Content-Length", 0))
                            except (TypeError, ValueError):
                                total = 0
                            total = max(total, resume_from)
                        # If this is a resumed 206 and no strong validator
                        # proved the old prefix belongs to this response, verify
                        # overlapping samples before appending any suffix.
                        if resume_from > 0 and not guard.strong_identity_verified:
                            if not (
                                loaded_single is not None
                                and attempt == 1
                                and resume_from == preflight_verified_size
                            ):
                                overlap_ok, overlap_reason = self._verify_tmp_overlap(
                                    url,
                                    tmp_path,
                                    resume_from,
                                    total or known_total or expected_size,
                                )
                                if not overlap_ok:
                                    self._print(
                                        "[yellow]? Existing temp prefix "
                                        f"conflicts with the server ({overlap_reason}) "
                                        "- restarting from zero.[/yellow]"
                                    )
                                    try:
                                        tmp_path.unlink(missing_ok=True)
                                    except OSError:
                                        pass
                                    state_mgr.delete()
                                    ledger.reset(0, 0)
                                    guard = _EntityGuard()
                                    known_total = 0
                                    resume_from = 0
                                    raise requests.ConnectionError(
                                        "single-stream resume overlap conflict"
                                    )
                    else:
                        if identity_encoded:
                            try:
                                total = int(response.headers.get("Content-Length", 0))
                            except (TypeError, ValueError):
                                total = 0
                        else:
                            # Transparent decoding changes the byte count; do
                            # not pretend Content-Length describes the decoded
                            # entity.
                            total = 0
                        if resume_from > 0:
                            try:
                                tmp_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                            resume_from = 0
                            ledger.reset(0, 0)

                    if total > 0:
                        if known_total and total != known_total:
                            try:
                                tmp_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                            state_mgr.delete()
                            ledger.reset(0, 0)
                            guard = _EntityGuard()
                            known_total = 0
                            resume_from = 0
                            self._print(
                                "[yellow]? Server file size changed during the "
                                "download - restarting from zero.[/yellow]"
                            )
                            raise requests.ConnectionError(
                                "remote file size changed during download"
                            )
                        known_total = total
                        self._report_state["expected_length"] = total
                        self._report_state["length_known"] = True

                    # Persist identity before any body bytes land so a crash or
                    # power loss leaves a sidecar that lets a future process
                    # distinguish the same entity from a replacement.
                    self._save_resume_state(
                        state_mgr, url, total or known_total, [], 1,
                        guard, layout="single",
                        final_url=getattr(response, "url", "") or "",
                    )

                    progress_context = (
                        create_download_progress(speed_tracker)
                        if self.show_progress
                        else nullcontext(None)
                    )
                    with progress_context as progress:
                        task_id = (
                            progress.add_task(
                                file_path.name[:50],
                                total=total or None,
                                completed=resume_from,
                            )
                            if progress is not None
                            else None
                        )
                        downloaded = resume_from
                        mode = "ab" if resume_from > 0 else "wb"
                        ledger.set_total(total)
                        with open(tmp_path, mode, buffering=_PART_WRITE_BUFFER) as dest:
                            for raw_chunk in response.iter_content(chunk_size):
                                if cancel_event.is_set() or self._ctl_cancelled(control):
                                    self.last_error = "Cancelled"
                                    return False
                                if not self._ctl_wait(control):
                                    return False
                                if not raw_chunk:
                                    continue

                                self._throttle(len(raw_chunk), control)

                                if not self._ctl_wait(control):
                                    return False

                                dest.write(raw_chunk)
                                chunk_len = len(raw_chunk)
                                downloaded += chunk_len
                                if not first_byte_seen:
                                    first_byte_seen = True
                                    self._tighten_read_timeout(
                                        response, self._startup_timeouts(True, None)[1],
                                    )
                                    self._fire_first_byte()

                                ledger.add(chunk_len)
                                speed_tracker.add(chunk_len)
                                if progress is not None and task_id is not None:
                                    progress.update(task_id, advance=chunk_len)

                            ledger.report(force=True)
                            dest.flush()

                if (
                    self.config.verify_size
                    and total > 0
                    and tmp_path.stat().st_size != total
                ):
                    raise requests.ConnectionError(
                        f"Incomplete download: {tmp_path.stat().st_size}/{total}"
                    )

                output_ok, output_err = self._validate_output(
                    tmp_path,
                    total if self.config.verify_size else 0,
                    expected_hash if (verify_checksum and expected_hash) else "",
                )
                self._report_state["validation"] = (
                    "passed" if output_ok else (output_err or "rejected")
                )
                if not output_ok:
                    self.last_error = output_err
                    self._report_state["checksum_verified"] = False
                    self._report_state["structural_verified"] = False
                    self._print(f"[bold red]{output_err}")
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    state_mgr.delete()
                    return False
                self._report_state["checksum_verified"] = bool(
                    verify_checksum and expected_hash
                )
                self._report_state["structural_verified"] = bool(
                    self.config.verify_size and total > 0
                )
                if verify_checksum and expected_hash:
                    self._print("[green]Checksum verified![/green]")
                state_mgr.delete()
                safe_rename(tmp_path, file_path)
                try:
                    actual_size = file_path.stat().st_size
                    self._report_state["segments"] = [
                        SegmentReport(
                            index=0,
                            start=0,
                            end=max(0, actual_size - 1),
                            expected=total or actual_size,
                            written=actual_size,
                            complete=True,
                        )
                    ]
                except OSError:
                    pass
                self._print(f"[bold green]Saved: {file_path}[/bold green]")
                return True

            except (requests.RequestException, OSError) as exc:
                retryable, status = _is_retryable_exception(exc)
                try:
                    _retry_after = _retry_after_seconds(exc)
                except Exception:
                    _retry_after = None
                if (
                    status in (401, 403)
                    and not self.session.should_omit_referer(url)
                    and self.session.mark_no_referer(url)
                ):
                    self._print(
                        "[yellow]Server rejected the request while a Referer "
                        "was sent; retrying without one.[/yellow]"
                    )
                    continue
                self._record_origin_rate_limit(url, exc, status, _retry_after)
                will_retry = bool(
                    retryable
                    and attempt < max_retries
                    and (first_byte_seen or attempt < startup_attempts)
                )
                stalled = first_byte_seen and _is_timeout_like(exc)
                self._record_failure_metrics(
                    exc, status, first_byte_seen=first_byte_seen,
                    will_retry=will_retry, stalled=stalled,
                )
                if not will_retry:
                    self.last_error = friendly_error_message(
                        exc, status, will_retry=False
                    )
                    detail = f" (HTTP {status})" if status else ""
                    self._print(
                        f"[red]Download failed (attempt {attempt}/{max_retries})"
                        f"{detail}: {redact_secrets(str(exc))}[/red]"
                    )
                    return False
                delay = _retry_delay(
                    attempt,
                    self.config,
                    status,
                    started=first_byte_seen,
                    retry_after=_retry_after,
                )
                if first_byte_seen and status is None:
                    delay = min(
                        delay,
                        _RESUME_RETRY_BASE * (2 ** min(attempt - 1, 2)),
                    )
                    if stalled:
                        delay = min(delay, _STALL_RETRY_DELAY)
                if not first_byte_seen:
                    delay = min(delay, _STARTUP_MAX_BACKOFF)
                    if time.monotonic() + delay > startup_deadline:
                        self.last_error = (
                            "Server accepted the connection but sent no data within "
                            f"{self._startup_budget():.0f}s. It may be down, "
                            "rate-limiting, or waiting for a browser session."
                        )
                        self._print(f"[red]{self.last_error}[/red]")
                        return False
                next_retry_delay = delay
                continue
            finally:
                if meter is not None:
                    meter.exit()
                self._budget.release()

        return False

    # ------------------------------------------------------------------ #
    # Scheduling
    def _validate_output(
        self,
        file_path: Path,
        expected_size: int,
        expected_hash: str = "",
    ) -> tuple:
        """Final gate: is the file on disk actually the file that was asked for?

        Called once, immediately before a download reports success, so the
        definition of "complete" lives in one place instead of being spread
        across every early-return on the way here.  A download becomes
        ``Completed`` only if this returns ``True``.
        """
        if not file_path.exists():
            return False, "The finished file is missing from disk."
        actual = file_path.stat().st_size
        if actual <= 0:
            return False, "The finished file is empty."
        if expected_size > 0 and actual != expected_size:
            return (
                False,
                f"Integrity check failed: the finished file is {actual} bytes "
                f"but the server declared {expected_size}.",
            )
        if expected_hash:
            try:
                algorithm = detect_hash_algorithm(expected_hash)
            except ValueError as exc:
                return False, str(exc)
            actual_hash = calculate_checksum(file_path, algorithm)
            if actual_hash.lower() != expected_hash.strip().lower():
                return (
                    False,
                    f"Checksum mismatch: expected {expected_hash}, got {actual_hash}.",
                )
        return True, ""

    # ------------------------------------------------------------------ #
    def _fetch_validators(self, url: str) -> tuple:
        """Return ``(ETag, Last-Modified)`` for *url*, or ``("", "")``.

        One byte is enough: the validators live in the response headers.  Any
        failure returns empty strings, which the caller reads as "cannot tell"
        - never as "changed", because refusing every resume after a transient
        network blip would be worse than the risk it avoids.  The final
        response URL is recorded in ``self._last_validator_final_url`` so a
        redirect to a different origin can be detected before trusting a
        partial file.
        """
        self._last_validator_final_url = ""
        try:
            if self._origin_limiter.gate_remaining(url) > 0.0:
                return "", ""
        except Exception:
            pass
        headers = build_browser_headers(
            url,
            self.config.user_agent,
            range_header="bytes=0-0",
            accept="*/*",
            omit_referer=self.session.should_omit_referer(url),
        )
        try:
            with self.smart_request(
                url,
                headers=headers,
                stream=True,
                timeout=(
                    float(self.config.probe_connect_timeout),
                    float(self.config.probe_read_timeout),
                ),
                session=self.session.probe_session,
            ) as response:
                if getattr(response, "status_code", None) == 429:
                    try:
                        self._origin_limiter.note_rate_limit(
                            getattr(response, "url", None) or url,
                            retry_after_from_headers(response.headers),
                        )
                        self._count("origin_cooldowns")
                    except Exception:
                        pass
                    return "", ""
                if getattr(response, "status_code", None) not in (200, 206):
                    return "", ""
                encoding = (
                    response.headers.get("Content-Encoding") or ""
                ).strip().lower()
                if encoding not in ("", "identity", "none"):
                    return "", ""
                self._last_validator_final_url = str(
                    getattr(response, "url", "") or ""
                )
                return (
                    (response.headers.get("ETag") or "").strip(),
                    (response.headers.get("Last-Modified") or "").strip(),
                )
        except requests.RequestException:
            return "", ""

    def _fetch_range_window(
        self, url: str, start: int, end: int, total_size: int
    ) -> tuple:
        """Fetch exactly one small verified range window from the server.

        Returns ``(bytes, error)``.  On any transport, HTTP, encoding or
        Content-Range inconsistency the bytes are ``None`` and *error* explains
        why; callers decide whether to skip a best-effort layout probe or treat
        a resume-overlap failure as unsafe.
        """
        headers = build_browser_headers(
            url,
            self.config.user_agent,
            range_header=f"bytes={start}-{end}",
            accept="*/*",
            omit_referer=self.session.should_omit_referer(url),
        )
        try:
            with self.smart_request(
                url,
                headers=headers,
                stream=True,
                timeout=(
                    float(self.config.probe_connect_timeout),
                    float(self.config.probe_read_timeout),
                ),
                session=self.session.probe_session,
            ) as response:
                if getattr(response, "status_code", None) == 429:
                    try:
                        self._origin_limiter.note_rate_limit(
                            getattr(response, "url", None) or url,
                            retry_after_from_headers(response.headers),
                        )
                        self._count("origin_cooldowns")
                    except Exception:
                        pass
                    return None, "HTTP 429 while verifying range"
                range_ok, range_error = _validate_ranged_response(
                    response, start, end, total_size
                )
                if not range_ok:
                    return None, range_error
                need = end - start + 1
                data = bytearray()
                raw = getattr(response, "raw", None)
                if raw is not None and hasattr(raw, "read"):
                    try:
                        while len(data) < need:
                            chunk = raw.read(need - len(data), decode_content=True)
                            if not chunk:
                                break
                            data.extend(chunk)
                    except Exception as exc:
                        return None, f"{type(exc).__name__}: {exc}"
                else:  # pragma: no cover - requests always exposes raw
                    try:
                        for chunk in response.iter_content(min(64 * 1024, need)):
                            if not chunk:
                                continue
                            data.extend(chunk)
                            if len(data) >= need:
                                break
                    except Exception as exc:
                        return None, f"{type(exc).__name__}: {exc}"
                if len(data) < need:
                    return None, f"short verification body ({len(data)}/{need})"
                # Return the warm connection to the pool when the response
                # carried exactly this validated range and full byte count;
                # otherwise let the context manager close it safely.
                try:
                    declared_len = response.headers.get("Content-Length")
                    declared_ok = (
                        declared_len is not None
                        and int(declared_len) == need
                    )
                    span = _content_range_span(
                        response.headers.get("Content-Range") or ""
                    )
                    exact_range = (
                        span is not None
                        and span[0] == start
                        and span[1] == end
                    )
                    if declared_ok and exact_range and len(data) == need:
                        response._content_consumed = True
                except Exception:
                    pass
                return bytes(data[:need]), ""
        except requests.RequestException as exc:
            return None, f"{type(exc).__name__}: {exc}"
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _collect_overlap_windows(spans: list) -> tuple:
        """Read small local sample windows from existing partial/verified data.

        Each span is ``(absolute_start, length, source_path, base_seek)`` where
        ``base_seek`` is the file offset corresponding to ``absolute_start``.
        Every span gets start / middle / end samples (deduplicated and capped)
        so identical bytes can be confirmed and conflicts detected cheaply.
        """
        window = 64
        raw_windows = []
        seen = set()
        for span_start, span_len, source_path, base_seek in spans:
            try:
                span_start = int(span_start)
                span_len = int(span_len)
                base_seek = int(base_seek)
            except (TypeError, ValueError):
                return None, "invalid partial-span coordinates"
            if span_len <= 0:
                continue
            length = min(window, span_len)
            starts = [span_start]
            if span_len > length:
                starts.append(span_start + (span_len - length) // 2)
                starts.append(span_start + span_len - length)
            for abs_start in starts:
                file_offset = base_seek + (abs_start - span_start)
                key = (abs_start, length, str(source_path), file_offset)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    with open(source_path, "rb") as handle:
                        handle.seek(file_offset)
                        local = handle.read(length)
                except OSError as exc:
                    return None, f"could not read existing partial bytes: {exc}"
                if len(local) != length:
                    return None, (
                        f"existing partial bytes at offset {abs_start} are short "
                        f"({len(local)}/{length})"
                    )
                raw_windows.append((abs_start, abs_start + length - 1, local))
        raw_windows.sort(key=lambda item: item[0])
        if len(raw_windows) > 24:
            last = len(raw_windows) - 1
            keep = sorted({round(i * last / 23) for i in range(24)})
            raw_windows = [raw_windows[i] for i in keep]
        return raw_windows, ""

    def _verify_spans_overlap(
        self, url: str, spans: list, total_size: int
    ) -> tuple:
        """Compare sampled existing bytes with fresh server range responses.

        Returns ``(True, "")`` when every sample matches, otherwise
        ``(False, reason)``.  A conflicting or unverifiable overlap is never
        trusted and causes the caller to discard the partial data safely.
        """
        windows, error = self._collect_overlap_windows(spans)
        if windows is None:
            return False, error
        if not windows:
            return True, ""
        try:
            if self._origin_limiter.gate_remaining(url) > 0.0:
                return False, "origin is cooling down after HTTP 429"
        except Exception:
            pass
        # Ensure the probe session exists before worker threads access it.
        _ = self.session.probe_session

        def check(item):
            start, end, local = item
            remote, err = self._fetch_range_window(url, start, end, total_size)
            return start, local, remote, err

        results = []
        if len(windows) == 1:
            results.append(check(windows[0]))
        else:
            pool = ThreadPoolExecutor(
                max_workers=min(8, len(windows)),
                thread_name_prefix="n13-verify",
            )
            try:
                futures = [pool.submit(check, item) for item in windows]
                for future in futures:
                    results.append(future.result())
            finally:
                pool.shutdown(wait=True)
        for start, local, remote, err in results:
            if err:
                return (
                    False,
                    f"could not verify existing partial bytes at offset {start}: {err}",
                )
            if remote != local:
                return (
                    False,
                    f"Integrity check failed: existing partial bytes at offset "
                    f"{start} conflict with the server's current content.",
                )
        return True, ""

    def _verify_resume_overlap(
        self, url: str, loaded, file_path: Path, total_size: int
    ) -> tuple:
        """Verify already-written resume prefixes when no strong ETag proves identity."""
        spans = []
        layout = getattr(loaded, "layout", "parts")
        if layout == "direct":
            try:
                file_size = file_path.stat().st_size if file_path.exists() else 0
            except OSError:
                file_size = 0
            for part in sorted(loaded.parts, key=lambda p: p.start):
                reachable = max(0, min(part.end + 1, file_size, total_size) - part.start)
                written = min(max(0, part.written), part.size, reachable)
                if written > 0:
                    spans.append((part.start, written, file_path, part.start))
        elif layout == "parts":
            for part in sorted(loaded.parts, key=lambda p: p.start):
                try:
                    actual = (
                        min(part.size, part.path.stat().st_size)
                        if part.path.exists()
                        else 0
                    )
                except OSError:
                    actual = 0
                if actual > 0:
                    spans.append((part.start, actual, part.path, 0))
        return self._verify_spans_overlap(url, spans, total_size)

    def _verify_tmp_overlap(
        self, url: str, tmp_path: Path, resume_from: int, total_size: int
    ) -> tuple:
        """Verify a pre-existing single-stream temp prefix against the server."""
        if resume_from <= 0:
            return True, ""
        spans = [(0, int(resume_from), tmp_path, 0)]
        return self._verify_spans_overlap(url, spans, total_size)

    def _verify_part_layout(
        self,
        url: str,
        parts: List[DownloadPart],
        total_size: int,
    ) -> tuple:
        """Cross-check the assembled byte layout against the server itself.

        Header validation proves a 206 *claims* to carry the requested range;
        it cannot prove the body is really those bytes.  The old check probed
        only the first seam, so a wrong-offset body in a later segment still
        passed as success (reproduced with a handler that shifted every range
        starting in the second half of the file).  We now verify every seam
        (both sides of each boundary) and, for reasonably sized plans, the
        midpoint of each part.  Probes run in a small bounded pool so the
        extra coverage costs roughly one round trip rather than N round trips.
        """
        if len(parts) < 2 or total_size <= 0:
            return True, ""
        try:
            if self._origin_limiter.gate_remaining(url) > 0.0:
                # The origin is cooling down after a 429; the layout probe is
                # best-effort and must not bypass the shared cooldown.
                return True, ""
        except Exception:
            pass

        ordered = sorted(parts, key=lambda p: p.start)
        covered = 0
        for part in ordered:
            if part.start != covered or part.end < part.start or part.end >= total_size:
                return (
                    False,
                    "Integrity check failed: segment layout has a gap, overlap "
                    "or out-of-range boundary.",
                )
            covered = part.end + 1
        if covered != total_size:
            return (
                False,
                "Integrity check failed: segment layout does not cover the "
                "declared entity length.",
            )

        probe_windows = []
        seen_windows = set()

        def _add_window(start: int, end: int) -> None:
            start = max(0, min(int(start), total_size - 1))
            end = max(start, min(int(end), total_size - 1))
            if end < start:
                return
            key = (start, end)
            if key in seen_windows:
                return
            seen_windows.add(key)
            probe_windows.append(key)

        # Every adjacent-part seam window straddles a boundary.  To keep the
        # verification cost bounded (and roughly one round trip like the old
        # single-seam check), select at most 8 windows evenly across the plan;
        # small plans also get each part's midpoint when the budget remains.
        seam_windows = []
        for prev, cur in zip(ordered, ordered[1:]):
            seam = prev.end
            seam_windows.append((
                max(0, seam - 15), min(total_size - 1, seam + 15 + 1)
            ))
        if len(seam_windows) > 8:
            last = len(seam_windows) - 1
            keep = sorted({round(i * last / 7) for i in range(8)})
            for idx in keep:
                _add_window(*seam_windows[idx])
        else:
            for start, end in seam_windows:
                _add_window(start, end)
            remaining = 8 - len(probe_windows)
            if remaining > 0:
                mid_windows = []
                for part in ordered:
                    center = part.start + max(0, (part.size - 1) // 2)
                    mid_windows.append((
                        max(part.start, center - 15),
                        min(part.end, center + 15),
                    ))
                if len(mid_windows) > remaining:
                    last = len(mid_windows) - 1
                    keep = sorted({
                        round(i * last / max(1, remaining - 1))
                        for i in range(remaining)
                    })
                    mid_windows = [mid_windows[i] for i in keep]
                for start, end in mid_windows:
                    _add_window(start, end)

        if not probe_windows:
            return True, ""

        def _read_layout_window(start: int, end: int):
            assembled = bytearray()
            position = start
            for part in ordered:
                if position > end:
                    break
                if not (part.start <= position <= part.end):
                    continue
                offset = position - part.start
                take = min(part.size - offset, end - position + 1)
                try:
                    with open(part.path, "rb") as handle:
                        handle.seek(part.start + offset if part.shared else offset)
                        chunk = handle.read(take)
                except OSError:
                    return None
                if len(chunk) != take:
                    return None
                assembled.extend(chunk)
                position += take
            if position <= end or len(assembled) != end - start + 1:
                return None
            return bytes(assembled)

        probes = []
        for start, end in probe_windows:
            local = _read_layout_window(start, end)
            if local is None:
                return (
                    False,
                    f"Integrity check failed: could not read downloaded bytes "
                    f"around offset {start} for layout verification.",
                )
            probes.append((start, end, local))

        # Make sure the probe session exists before pool workers use it.
        _ = self.session.probe_session

        def _query(item):
            start, end, local = item
            remote, err = self._fetch_range_window(url, start, end, total_size)
            return start, local, remote, err

        results = []
        if len(probes) == 1:
            results.append(_query(probes[0]))
        else:
            pool = ThreadPoolExecutor(
                max_workers=min(8, len(probes)),
                thread_name_prefix="n13-verify",
            )
            try:
                futures = [pool.submit(_query, item) for item in probes]
                for future in futures:
                    results.append(future.result())
            finally:
                pool.shutdown(wait=True)

        for start, local, probe, err in results:
            if err:
                log.debug(
                    "layout probe at offset %d skipped (%s)",
                    start, redact_secrets(err),
                )
                continue
            if probe != local:
                return (
                    False,
                    "Integrity check failed: the downloaded bytes around offset "
                    f"{start} do not match what the server returns for that range. "
                    "The file would have been the right size but the wrong content.",
                )
        return True, ""

    def wait_for_schedule(self, control=None) -> None:
        target = self.config.get_schedule_datetime()
        if not target:
            return
        now = datetime.now()
        if target > now:
            self._print(
                f"\n[bold yellow]Scheduled download waiting until: "
                f"{target.strftime('%Y-%m-%d %H:%M:%S')}[/bold yellow]"
            )
            while datetime.now() < target:
                if self._ctl_cancelled(control):
                    return
                time.sleep(0.5)

# ------------------------------------------------------------------ #
    # Main orchestration
    # ------------------------------------------------------------------ #
    def download_file(
        self,
        url: str,
        directory: Path,
        verify_checksum: bool = False,
        expected_hash: Optional[str] = None,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        control=None,
        pre_analysis=None,
        status_callback: Optional[Callable[[str], None]] = None,
        path_callback: Optional[Callable[[str], None]] = None,
        smart_callback: Optional[Callable[[str], None]] = None,
    ) -> bool:
        """Download one URL, always leaving a diagnostics record behind.

        This is a thin wrapper so the record is produced for *every* exit —
        including the early returns (cancellation, probe failure, the
        single-stream path) that happen before the transfer's own ``try``
        block begins and would otherwise leave ``last_report`` at ``None``.
        """
        self._report = None
        self._active_optimizer = None
        self._transfer_url = ""
        self._observed_final_url = ""
        self._entity_conflict_tolerated = False
        # Timestamp until which a slow local write is assumed to be the disk,
        # not the network: the transfer watchdog pauses shedding meanwhile.
        self._disk_slow_until = 0.0
        # Per-attempt hooks for the expiring server profile (in-memory only).
        self._profile_optimizer = None
        self._profile_origin = ""
        # One meter per attempt.  It counts real simultaneous requests, which
        # is the honest replacement for the harness's server-side peak counter.
        self._meter = ConnectionMeter()
        self._report_state = {
            "strategy": "", "range_supported": False, "expected_length": 0,
            "length_known": False, "parts": [], "validation": "",
            "checksum_verified": False, "structural_verified": False,
        }
        with self._metrics_lock:
            self._metrics = self._fresh_metrics()
        # Register this transfer so every download sees the same fair share of
        # the process-wide connection budget (see ConnectionBudget.fair_share).
        try:
            self._budget.enter_task()
        except Exception:  # pragma: no cover - bookkeeping must never fail a download
            pass
        # Bound before the call: if the implementation raises, the ``finally``
        # below still needs a value, and an UnboundLocalError there would mask
        # the real exception.
        outcome = False
        try:
            outcome = self._download_file_impl(
                url, directory, verify_checksum, expected_hash,
                progress_callback, control, pre_analysis, status_callback,
                path_callback, smart_callback,
            )
            return outcome
        finally:
            try:
                self._budget.exit_task()
            except Exception:  # pragma: no cover
                pass
            try:
                self._report_state["peak_connections"] = self._meter.peak
            except Exception:  # pragma: no cover - diagnostics only
                pass
            # The return value is the only authoritative success signal: the
            # timeline's "done" mark also fires on a failed single-stream
            # attempt, so inferring success from it would mislabel failures.
            self._report_state["ok"] = bool(outcome)
            # Update the expiring per-origin concurrency hint after the attempt.
            # Only a real adaptive plan has an optimizer; manual mode and
            # single-stream transfers leave the store untouched.
            try:
                _prof_opt = getattr(self, "_profile_optimizer", None)
                _prof_origin = getattr(self, "_profile_origin", "")
                if _prof_opt is not None and _prof_origin:
                    get_server_profiles().record(
                        _prof_origin,
                        ok=bool(outcome),
                        connections=_prof_opt.final_connections,
                        ceiling=_prof_opt.ceiling,
                        adverse=_prof_opt.adverse_events > 0,
                        fair_share_capped=_prof_opt.fair_share_capped,
                    )
            except Exception:  # pragma: no cover - profile hints are best-effort
                log.debug("could not update server profile", exc_info=True)
            try:
                self._report = self._build_report(url)
            except Exception:  # pragma: no cover - diagnostics are best-effort
                log.debug("could not build download report", exc_info=True)

    def _download_file_impl(
        self,
        url: str,
        directory: Path,
        verify_checksum: bool = False,
        expected_hash: Optional[str] = None,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        control=None,
        pre_analysis=None,
        status_callback: Optional[Callable[[str], None]] = None,
        path_callback: Optional[Callable[[str], None]] = None,
        smart_callback: Optional[Callable[[str], None]] = None,
    ) -> bool:
        # Per-download diagnostics and the first-byte signal start here, so a
        # reused controller instance never inherits the previous run's state.
        # (_report / _report_state are reset by the download_file wrapper.)
        self._timeline = DownloadTimeline()
        self._first_byte = threading.Event()
        self._first_byte_hook = (
            (lambda: self._notify_status(status_callback, "DOWNLOADING"))
            if status_callback is not None
            else None
        )
        self._timeline.mark("requested")
        self._startup_credit = float(
            getattr(pre_analysis, "probe_seconds", 0.0) or 0.0
        )
        probe_latency_s = float(
            getattr(pre_analysis, "probe_seconds", 0.0) or 0.0
        )
        self.wait_for_schedule(control)
        if self._ctl_cancelled(control):
            self._print("[yellow]Download cancelled before it started.[/yellow]")
            DownloadContext.clear()
            return False

        # Use a fresh pre-analysis (ANALYZING step) when available to avoid a
        # second network probe; otherwise probe here as before.  A FAILED probe
        # is never a hard gate: metadata discovery must not prevent the
        # transfer from starting, so we fall back to a direct download.
        resolved = ""
        if pre_analysis is not None and getattr(pre_analysis, "ok", False):
            reachable = True
            total_size = int(pre_analysis.total_size or 0)
            supports_range = bool(pre_analysis.supports_range)
            filename = getattr(pre_analysis, "filename", "") or ""
            error = ""
            resolved = str(getattr(pre_analysis, "final_url", "") or "")
        elif pre_analysis is not None:
            # The queue's ANALYZING step already probed this URL and failed —
            # do not re-probe; proceed straight to a direct download attempt.
            reachable = False
            total_size = 0
            supports_range = False
            filename = ""
            error = str(getattr(pre_analysis, "error", "") or "")
        else:
            from core.analyzer import analyze_url as _analyze_url

            self._print("[dim]Probing URL...[/dim]")
            _probe_started = time.monotonic()
            analysis = _analyze_url(url, self.config, self.session)
            probe_latency_s = time.monotonic() - _probe_started
            reachable = bool(analysis.ok)
            total_size = int(analysis.total_size or 0)
            supports_range = bool(analysis.supports_range)
            filename = analysis.filename or ""
            error = analysis.error or ""
            resolved = str(getattr(analysis, "final_url", "") or "")

        # Metadata is resolved (or deliberately skipped): from here on the only
        # thing that can delay the first byte is the transfer request itself.
        self._timeline.mark("metadata")

        if not reachable:
            if self._ctl_cancelled(control):
                DownloadContext.clear()
                self._print("[yellow]Download cancelled while checking the link.[/yellow]")
                self.last_error = "Cancelled"
                return False
            # Security blocks (private/local targets etc.) are NEVER bypassed
            # by the direct-download fallback — only metadata failures are.
            from core.security import validate_download_url

            sec_ok, sec_err = validate_download_url(
                url, block_private=self.config.block_private_urls
            )
            if not sec_ok:
                self.last_error = sec_err
                self._print(f"[red]{sec_err}[/red]")
                self._log_timeline(url, "blocked")
                return False
            self._print(
                f"[yellow]Probe failed ({error or 'unreachable'}); "
                "attempting direct download.[/yellow]"
            )
            total_size = 0
            supports_range = False
            if not filename:
                filename = _fallback_filename(url)

        if self._ctl_cancelled(control):
            self._print("[yellow]Download cancelled while checking the link.[/yellow]")
            DownloadContext.clear()
            self.last_error = "Cancelled"
            self._log_timeline(url, "cancelled")
            return False

        self._report_state.update(
            range_supported=bool(supports_range),
            expected_length=int(total_size or 0),
            length_known=bool(total_size),
            strategy="ranged" if supports_range and total_size else "single-stream",
        )

        # Redirect-chain reuse: when the probe resolved the URL to a final
        # destination, transfer against THAT URL directly instead of walking
        # the redirect chain a second time.  Task-scoped and strictly
        # validated: only http/https, and the resolved destination must pass
        # the same security checks as the original.  Anything else falls back
        # to the original URL (existing behaviour).
        transfer_url = url
        if resolved and resolved != url:
            from core.security import validate_download_url

            sec_ok, _ = validate_download_url(
                resolved, block_private=self.config.block_private_urls
            )
            if sec_ok and resolved.startswith(("http://", "https://")):
                transfer_url = resolved
                self._print(f"[dim]Using resolved URL: {redact_secrets(resolved)}[/dim]")
            else:
                self._print(
                    f"[dim]Resolved URL rejected by security checks; "
                    "using original URL.[/dim]"
                )

        self._transfer_url = transfer_url

        if filename:
            self._print(f"[green]✓ Detected file: {filename}[/green]")
        if total_size > 0:
            self._print(f"[green]✓ File size: {format_size(total_size)}[/green]")
        if supports_range:
            self._print("[green]✓ Server supports resume (range requests)[/green]")
        else:
            self._print(
                "[yellow]⚠ Server does not support range requests — "
                "single-thread mode[/yellow]"
            )

        # A direct-layout resume keeps its partial bytes in the destination
        # itself.  If the matching .dlstate exists, that file belongs to this
        # download and must be reused; the normal "avoid overwriting" rename
        # would strand it as file (1).bin and silently restart the transfer.
        resume_candidate = directory / fit_filename(directory, filename)
        resume_candidate_state = resume_candidate.with_suffix(
            resume_candidate.suffix + self.config.state_extension
        )
        if resume_candidate_state.exists():
            file_path = resume_candidate
        else:
            file_path = unique_filepath(directory, filename)
        if file_path.name != filename:
            self._print(f"[yellow]⚠ Using unique path: {file_path.name}[/yellow]")
        self._notify_status(path_callback, str(file_path))

        state_path = file_path.with_suffix(file_path.suffix + self.config.state_extension)
        can_resume = supports_range and total_size > 0

        # A direct-layout partial file can reach its full logical length once
        # the last range has written its tail, before validation has proved all
        # ranges present.  Its .dlstate is authoritative in that case, so a
        # full-sized file with a live state must never be treated as complete.
        if (
            file_path.exists()
            and total_size > 0
            and file_path.stat().st_size == total_size
            and not state_path.exists()
        ):
            self._print(f"[green]✓ Already complete: {file_path}")
            self._timeline.mark("done")
            self._log_timeline(url, "already-complete")
            return True

        # The destination folder is created only now, immediately before the
        # first byte can be written.  A probe that fails, a security rejection
        # or a cancellation must not leave an empty category folder behind.
        # An unusable destination must fail this download, not raise out of it:
        # ``mkdir`` raises NotADirectoryError when a path component is a file,
        # PermissionError for a read-only folder, and OSError for a bad drive.
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.last_error = (
                f"Cannot use the destination folder {directory}: {exc.strerror or exc}"
            )
            self._print(f"[red]{self.last_error}[/red]")
            DownloadContext.clear()
            return False

        # The transfer request is about to be issued.  Report CONNECTING rather
        # than DOWNLOADING: no body byte exists yet, and the task stays in
        # STARTING until one arrives, so a silent server cannot masquerade as a
        # running transfer.  (See _fire_first_byte.)
        self._notify_status(status_callback, "CONNECTING")
        self._timeline.mark("connect")

        # One progress ledger per download attempt, shared by the ranged and
        # the single-stream paths so a fallback restart is an explicit reset.
        ledger = ProgressLedger(
            total=total_size, initial=0, callback=progress_callback
        )

        trusted_checksum = False
        if verify_checksum and expected_hash:
            try:
                detect_hash_algorithm(expected_hash)
                trusted_checksum = True
            except (TypeError, ValueError):
                trusted_checksum = False

        if not can_resume:
            self._report_state["strategy"] = "single-stream"
            # A single-stream call can reuse only a matching "single" sidecar
            # plus its .tmp prefix.  Any stale ranged/direct/corrupt sidecar or
            # artifacts are discarded first so their bytes can never be
            # mistaken for the new transfer's prefix.
            if state_path.exists():
                prior_state = DownloadState(state_path).load()
                compatible = bool(
                    prior_state is not None
                    and prior_state.layout == "single"
                    and prior_state.url == url
                    and (
                        not prior_state.total_size
                        or not total_size
                        or prior_state.total_size == total_size
                    )
                )
                if not compatible:
                    if prior_state is not None and prior_state.layout != "single":
                        self._cleanup_stale_download_artifacts(file_path, prior_state)
                    else:
                        self._cleanup_stale_download_artifacts(file_path, None)
            try:
                ok = self.single_thread_download(
                    transfer_url, file_path, ledger, control=control,
                    meter=self._meter,
                    verify_checksum=verify_checksum,
                    expected_hash=expected_hash or "",
                    expected_size=total_size,
                )
                self._timeline.mark("done")
                self._log_timeline(url, "ok" if ok else "failed")
                return ok
            finally:
                DownloadContext.clear()

        if self._ctl_cancelled(control):
            self._print("[yellow]Download cancelled before transfer started.[/yellow]")
            DownloadContext.clear()
            self.last_error = "Cancelled"
            return False

        state_mgr = DownloadState(state_path)
        state_file_present = state_path.exists()
        loaded = state_mgr.load()
        if loaded is not None and loaded.layout == "single":
            # A single-stream sidecar does not describe a ranged part layout;
            # the ranged path starts clean rather than trusting a .tmp prefix.
            self._print(
                "[yellow]Resume state belongs to a single-stream attempt; "
                "starting fresh for ranged layout.[/yellow]"
            )
            self._cleanup_stale_download_artifacts(file_path, None)
            loaded = None
        elif loaded is None and state_file_present:
            self._print(
                "[yellow]Resume state was unreadable or corrupt - discarding "
                "stale partial metadata.[/yellow]"
            )
            self._cleanup_stale_download_artifacts(file_path, None)
        if loaded is not None and not _parts_within_directory(loaded.parts, directory):
            self._print(
                "[yellow]Resume state rejected (invalid part paths). "
                "Starting fresh.[/yellow]"
            )
            self._cleanup_stale_download_artifacts(file_path, None)
            loaded = None
        if loaded is not None and (
            loaded.url != url or loaded.total_size != total_size
        ):
            # A state file for a different URL or a different length describes a
            # different entity; its offsets mean nothing here.
            self._cleanup_stale_download_artifacts(file_path, loaded)
            loaded = None
        if loaded is not None and loaded.final_url and transfer_url != url:
            old_origin = origin_key(loaded.final_url)
            new_origin = origin_key(transfer_url)
            if old_origin and new_origin and old_origin != new_origin:
                self._print(
                    "[yellow]Redirect destination changed since this download "
                    "was paused - discarding the old partial data and starting "
                    "over.[/yellow]"
                )
                self._cleanup_stale_download_artifacts(file_path, loaded)
                loaded = None

        entity_guard = _EntityGuard(
            etag=loaded.etag if loaded is not None else "",
            last_modified=loaded.last_modified if loaded is not None else "",
        )
        if loaded is not None:
            # Clamp direct prefixes to the actual destination tail before any
            # overlap sample reads them; a stale state can only over-claim.
            if loaded.layout == "direct":
                try:
                    available_tail = (
                        file_path.stat().st_size if file_path.exists() else 0
                    )
                except OSError:
                    available_tail = 0
                for part in loaded.parts:
                    reachable = max(
                        0, min(part.end + 1, available_tail) - part.start
                    )
                    part.written = min(max(0, part.written), reachable)

            identity_proven_strong = False
            identity_conflict = False
            if loaded.etag or loaded.last_modified:
                # The resource may have been re-published since the state was
                # written.  One tiny range request answers that before a single
                # byte is appended to yesterday's data.
                current_etag, current_modified = self._fetch_validators(
                    transfer_url
                )
                if loaded.final_url and getattr(
                    self, "_last_validator_final_url", ""
                ):
                    if origin_key(self._last_validator_final_url) != origin_key(
                        loaded.final_url
                    ):
                        identity_conflict = True
                verdict = _resume_validator_verdict(
                    loaded.etag, loaded.last_modified,
                    current_etag, current_modified,
                )
                if verdict == "conflict":
                    identity_conflict = True
                elif verdict == "strong" and not identity_conflict:
                    identity_proven_strong = True
            elif loaded.final_url and transfer_url == url:
                # No validators to compare, but the redirect destination can
                # still be checked against the stored final origin.
                self._fetch_validators(transfer_url)
                if getattr(self, "_last_validator_final_url", ""):
                    if origin_key(self._last_validator_final_url) != origin_key(
                        loaded.final_url
                    ):
                        identity_conflict = True
            if identity_conflict:
                self._print(
                    "[yellow]The file on the server has changed since this "
                    "download was paused - discarding the partial data and "
                    "starting over.[/yellow]"
                )
                self._cleanup_stale_download_artifacts(file_path, loaded)
                loaded = None
                entity_guard = _EntityGuard()
            elif loaded is not None and not identity_proven_strong:
                # Weak/missing validators cannot prove byte identity.  Before
                # trusting any existing prefix, compare sample windows around
                # its start/middle/end with the server's current bytes.
                overlap_ok, overlap_reason = self._verify_resume_overlap(
                    transfer_url, loaded, file_path, total_size
                )
                if not overlap_ok:
                    self._print(
                        "[yellow]Existing partial data could not be proven "
                        f"identical ({overlap_reason}) - discarding it and "
                        "starting over.[/yellow]"
                    )
                    self._cleanup_stale_download_artifacts(file_path, loaded)
                    loaded = None
                    entity_guard = _EntityGuard()
                else:
                    self._print(
                        "[dim]Existing partial bytes overlap-verified against "
                        "the server.[/dim]"
                    )
        parts: Optional[List[DownloadPart]] = None
        parts: Optional[List[DownloadPart]] = None
        effective_threads = self.config.num_threads
        optimizer = None
        governor = None
        layout = "parts"            # "parts" = .partN + merge; "direct" = final file
        # Legacy/manual splits use the configured minimum range size.  When an
        # adaptive plan intentionally schedules finer tail tiles (Latency-aware
        # scheduler), build_parts must not re-cap the count back to the legacy
        # floor; derive the smallest floor that preserves the planned count.
        part_min_size = self.config.min_part_size

        # ---- Adaptive / Manual connection mode ------------------------
        # "manual" keeps the fixed thread count; every other value selects a
        # mode policy that changes how the adaptive controller behaves, not
        # just how many connections it is allowed.
        if is_adaptive(getattr(self.config, "connection_mode", MANUAL_MODE)):
            from core.optimizer import SmartOptimizer, policy_for

            mode = getattr(self.config, "connection_mode", "auto")
            optimizer = SmartOptimizer(
                max_connections=getattr(self.config, "smart_max_connections", 8),
                adaptive=getattr(self.config, "smart_adaptive", True),
                on_status=smart_callback,
                log=self._print,
                policy=policy_for(mode),
            )
            # Fair share first: the plan width and the starting connection
            # count must already respect the other downloads in flight, or the
            # first thing this transfer does is take every slot.
            try:
                optimizer.set_fair_ceiling(self._budget.fair_share())
            except Exception:  # pragma: no cover
                pass
            # Apply an expiring per-origin concurrency hint (Server
            # Intelligence).  It is only a starting point: the controller can
            # still lower or probe back up, and the hint expires.
            try:
                _origin = origin_key(transfer_url)
                self._profile_origin = _origin
                self._profile_optimizer = optimizer
                _prof = get_server_profiles().get(_origin)
                if _prof is not None and _prof.safe_connections > 0:
                    _ceiling_for_hint = min(
                        optimizer.connection_limit, optimizer.ceiling
                    )
                    _hint = max(1, min(_ceiling_for_hint, _prof.safe_connections))
                    optimizer.set_preferred_connections(_hint)
                    self._print(
                        f"[dim]Server profile: starting with {_hint} connection(s)[/dim]"
                    )
            except Exception:  # pragma: no cover - hints are best-effort
                pass
            effective_threads, governor = optimizer.start(
                total_size, supports_range, self.config.min_part_size,
                latency_s=probe_latency_s,
            )
            if effective_threads > 0 and total_size > 0:
                planned_tile_floor = max(
                    64 * 1024, int(total_size) // max(1, int(effective_threads))
                )
                if planned_tile_floor < part_min_size:
                    part_min_size = planned_tile_floor
            if self._limiter is not None and self._limiter.enabled:
                optimizer.set_speed_limited(True)
            self._active_optimizer = optimizer
        else:
            effective_threads = self.config.num_threads

        # The optimizer schedules the original coarse ranges.  Tail fanout is
        # a physical direct-write layout detail only: it must not increase the
        # optimizer's connection allowance or alter its adaptation cutoff.
        base_range_count = effective_threads
        tail_fanout = getattr(optimizer, "tail_fanout", 1)
        # A legacy .partN resume stays on its uniform layout; only a fresh
        # direct plan or an existing direct plan uses the tail pieces.
        use_tail_fanout = (
            supports_range
            and total_size > 0
            and base_range_count > 1
            and (loaded is None or getattr(loaded, "layout", "parts") == "direct")
        )
        planned_tail_fanout = tail_fanout if use_tail_fanout else 1
        effective_threads = base_range_count + max(0, int(planned_tail_fanout) - 1)

        if loaded is not None:
            saved_threads = loaded.num_threads
            old_parts = loaded.parts
            layout = loaded.layout
            if not _parts_within_directory(old_parts, directory):
                self._print(
                    "[yellow]Resume state rejected (invalid part paths). "
                    "Starting fresh.[/yellow]"
                )
                state_mgr.delete()
                loaded = None
                parts = None
            elif layout == "direct":
                # The final file is the resume medium.  A state file written
                # before a crash can be behind what actually reached disk, but
                # never ahead if we clamp each prefix to the file's real tail;
                # re-downloading a few bytes is safe, trusting a stale offset
                # is not.
                available_tail = file_path.stat().st_size if file_path.exists() else 0
                for part in old_parts:
                    reachable = max(0, min(part.end + 1, available_tail) - part.start)
                    part.written = min(part.written, reachable)
                desired_parts = build_direct_parts(
                    total_size, base_range_count, file_path, part_min_size,
                    tail_fanout=planned_tail_fanout,
                )
                same_layout = (
                    [(p.index, p.start, p.end) for p in old_parts]
                    == [(p.index, p.start, p.end) for p in desired_parts]
                )
                if saved_threads == effective_threads and same_layout:
                    parts = old_parts
                    self._print("[cyan]Resuming previous download...[/cyan]")
                else:
                    self._print(
                        "[yellow]Range layout/thread count changed "
                        f"({saved_threads}→{effective_threads}); "
                        "remapping ranges...[/yellow]"
                    )
                    parts = desired_parts
                    _carry_direct_coverage(old_parts, parts, available_tail)
            elif saved_threads == effective_threads:
                parts = old_parts
                self._print("[cyan]Resuming previous download...[/cyan]")
            else:
                self._print(
                    f"[yellow]Thread count changed ({saved_threads}→{effective_threads}); "
                    "remapping parts...[/yellow]"
                )
                parts = remap_parts_for_resume(
                    old_parts,
                    total_size,
                    effective_threads,
                    file_path,
                    part_min_size,
                )
            if parts is not None:
                effective_threads = len(parts)
            if parts is not None and parts is not old_parts:
                self._save_resume_state(
                    state_mgr, url, total_size, parts, effective_threads,
                    entity_guard, layout=layout,
                )
        else:
            parts = None

        if parts is None:
            # A fresh ranged plan must never inherit orphan .partN/.tmp bytes
            # or an old sidecar left next to the chosen destination name.
            self._cleanup_stale_download_artifacts(file_path, None)
            use_direct = supports_range and total_size > 0 and effective_threads > 1
            if use_direct:
                # Write each range straight into its final offset.  There is no
                # whole-file merge to run afterwards, so post processing is
                # validation only.  Resume state keeps per-range prefixes.
                parts = build_direct_parts(
                    total_size, base_range_count, file_path,
                    part_min_size,
                    tail_fanout=planned_tail_fanout,
                )
                layout = "direct"
                try:
                    file_path.parent.mkdir(parents=True, exist_ok=True)
                    # Truncate/create so stale bytes from an unreusable partial
                    # can never survive in a range that has not been written.
                    with open(file_path, "wb"):
                        pass
                except OSError as exc:
                    self.last_error = (
                        f"Cannot create the destination file {file_path}: {exc}"
                    )
                    self._print(f"[red]{self.last_error}[/red]")
                    DownloadContext.clear()
                    return False
            else:
                parts = build_parts(
                    total_size,
                    effective_threads,
                    file_path,
                    part_min_size,
                )
                layout = "parts"
            effective_threads = len(parts)
            if (
                not is_adaptive(getattr(self.config, "connection_mode", MANUAL_MODE))
                and effective_threads < self.config.num_threads
            ):
                self._print(
                    f"[yellow]⚠ Reduced threads to {effective_threads} "
                    f"for file size {format_size(total_size)}[/yellow]"
                )
            self._save_resume_state(
                state_mgr, url, total_size, parts, effective_threads,
                entity_guard, layout=layout,
            )

        # Expose the segment plan to the diagnostics record while the parts are
        # still live: after a merge they are deleted, so reading their sizes
        # later would report zero.
        self._report_state["parts"] = parts

        # NOTE: DOWNLOADING is deliberately *not* announced here.  The engine
        # announces it from _fire_first_byte() when the first body byte lands,
        # so the task stays in STARTING while the parts are still connecting.
        # Announcing it here made a silent server look like a running transfer.
        DownloadContext.begin(
            state_mgr, url, total_size, parts, effective_threads, layout=layout,
            entity_guard=entity_guard, final_url=transfer_url,
        )

        already_bytes = sum(p.downloaded_size for p in parts)
        pending_parts = [p for p in parts if not p.is_complete]

        # Direct-layout ranges can be split at their written frontier by an
        # idle worker (tail work-stealing) and watched for stalls/slow sockets.
        coordinator: Optional[PartCoordinator] = None
        if layout == "direct" and pending_parts:
            try:
                coordinator = PartCoordinator(
                    parts,
                    build_split_floor(
                        part_min_size,
                        int(getattr(self.config, "min_part_size", 0) or 0),
                    ),
                )
            except Exception:
                coordinator = None

        def _state_parts() -> List[DownloadPart]:
            return coordinator.snapshot() if coordinator is not None else parts

        try:
            DownloadContext.set_parts_getter(_state_parts)
        except Exception:
            pass

        speed_tracker = SpeedTracker(
            window_size=self.config.speed_window_size,
            sample_interval=self.config.speed_sample_interval,
        )
        speed_tracker.seed(already_bytes)

        # A direct layout has no .partN files whose length can recover progress
        # after SIGKILL.  Checkpoint the per-range prefixes periodically; a
        # crash can lose at most one interval, and conservative clamping on
        # resume makes even a stale snapshot safe to continue from.
        checkpoint_stop = threading.Event()
        checkpoint_thread: Optional[threading.Thread] = None

        def _stop_checkpoint() -> None:
            checkpoint_stop.set()
            if checkpoint_thread is not None:
                checkpoint_thread.join(timeout=2)

        if layout == "direct" and pending_parts:
            def _checkpoint_loop() -> None:
                while not checkpoint_stop.wait(5.0):
                    self._save_resume_state(
                        state_mgr, url, total_size, _state_parts(),
                        effective_threads, entity_guard, layout=layout,
                    )

            checkpoint_thread = threading.Thread(
                target=_checkpoint_loop, name="n13-checkpoint", daemon=True
            )
            checkpoint_thread.start()

        try:
            if pending_parts:
                progress_context = (
                    create_download_progress(speed_tracker)
                    if self.show_progress
                    else nullcontext(None)
                )
                with progress_context as progress:
                    task_id = (
                        progress.add_task(
                            file_path.name[:50],
                            total=total_size,
                            completed=already_bytes,
                        )
                        if progress is not None
                        else None
                    )

                    # Smart mode: feed the optimizer from the (coalesced)
                    # progress path so it observes aggregate throughput.
                    if optimizer is not None:
                        _base_cb = progress_callback

                        def _smart_cb(completed: int, total: int) -> None:
                            try:
                                optimizer.observe(completed, total)
                            except Exception:
                                pass
                            if _base_cb:
                                _base_cb(completed, total)

                        progress_callback = _smart_cb

                    # The single source of truth for "bytes written" during
                    # this transfer.  Monotonic by construction, coalesced, and
                    # serialised so the UI can never see it go backwards.
                    # Reuse the attempt's ledger so a later single-stream
                    # fallback resets the same counter the UI is watching.
                    ledger.set_callback(progress_callback)
                    ledger.set_total(total_size)
                    ledger.raise_to(already_bytes)
                    ledger.report(force=True)

                    failed_parts: List[DownloadPart] = []
                    # A bounded worker pool pulls queued ranges instead of
                    # spawning one mostly-blocked thread per range.  Workers
                    # keep arriving for the next small tile while any single
                    # slow connection drains only its own tile, removing the
                    # large-range tail that fixed per-thread ranges created.
                    if governor is not None and optimizer is not None:
                        pool_workers = max(
                            1, min(len(pending_parts), optimizer.connection_limit)
                        )
                    else:
                        pool_workers = max(len(pending_parts), self.config.num_threads)
                    range_state = _RangeState()

                    if coordinator is not None:
                        # Dynamic workers: claim queued ranges, and when the
                        # queue is empty split a lagging active range's
                        # remaining bytes for an idle connection so the tail
                        # is finished by spare workers instead of one socket.
                        worker_count = max(1, int(pool_workers))
                        pool = _new_part_pool(worker_count)
                        steal_min_eta = max(
                            0.75, min(4.0, float(probe_latency_s or 0.0) * 2.0)
                        )

                        def _run_worker_loop() -> List[DownloadPart]:
                            local_failed: List[DownloadPart] = []
                            while not self._ctl_cancelled(control):
                                if range_state.unusable:
                                    break
                                part = coordinator.next_part()
                                if part is None:
                                    if range_state.unusable:
                                        break
                                    part = coordinator.try_steal(
                                        min_eta_s=steal_min_eta,
                                    )
                                    if part is None:
                                        if not coordinator.has_pending_work():
                                            break
                                        coordinator.wait_for_change(0.05)
                                        continue
                                try:
                                    ok = self.download_part(
                                        transfer_url,
                                        part,
                                        progress,
                                        task_id,
                                        ledger,
                                        speed_tracker,
                                        total_size,
                                        control,
                                        optimizer=optimizer,
                                        range_state=range_state,
                                        entity_guard=entity_guard,
                                        meter=self._meter,
                                        slot_governor=governor,
                                        coordinator=coordinator,
                                        tolerate_entity_conflict=trusted_checksum,
                                    )
                                except Exception as exc:
                                    self._print(
                                        f"[red]Part {part.index} error: {exc}"
                                    )
                                    ok = False
                                finally:
                                    try:
                                        ledger.raise_to(coordinator.total_written())
                                    except Exception:
                                        pass
                                if not ok:
                                    local_failed.append(part)
                                    if self._ctl_cancelled(control) or range_state.unusable:
                                        break
                            return local_failed

                        try:
                            worker_futures = [
                                pool.submit(_run_worker_loop)
                                for _ in range(worker_count)
                            ]
                            pending_futures = set(worker_futures)
                            while pending_futures:
                                if self._ctl_cancelled(control):
                                    coordinator.abort_all("cancel")
                                elif range_state.unusable:
                                    # Entity/range conflict makes the whole
                                    # ranged plan void.  Stop in-flight range
                                    # bodies now instead of downloading bytes
                                    # that will be discarded before fallback.
                                    coordinator.abort_all("unusable")
                                done, pending_futures = futures_wait(
                                    pending_futures, timeout=0.15
                                )
                                for fut in done:
                                    try:
                                        failed_parts.extend(fut.result())
                                    except Exception as exc:
                                        self._print(
                                            f"[red]Worker error: {exc}"
                                        )
                                if pending_futures:
                                    try:
                                        self._monitor_transfer(
                                            coordinator, control, probe_latency_s
                                        )
                                    except Exception:
                                        pass
                            if getattr(coordinator, "total_splits", 0):
                                self._count(
                                    "suffix_splits", coordinator.total_splits
                                )
                        finally:
                            pool.shutdown(wait=False)
                    else:
                        pool = _new_part_pool(pool_workers)

                        def _run_part(part: DownloadPart) -> bool:
                            try:
                                return self.download_part(
                                    transfer_url,
                                    part,
                                    progress,
                                    task_id,
                                    ledger,
                                    speed_tracker,
                                    total_size,
                                    control,
                                    optimizer=optimizer,
                                    range_state=range_state,
                                    entity_guard=entity_guard,
                                    meter=self._meter,
                                    # The connection slot is acquired per network
                                    # attempt inside download_part, so a part
                                    # sleeping in retry backoff never parks a
                                    # governed connection slot while healthy
                                    # queued ranges could be transferring.
                                    slot_governor=governor,
                                    tolerate_entity_conflict=trusted_checksum,
                                )
                            finally:
                                # Reconcile upwards against what is actually on
                                # disk: the part handles are buffered, so the sum of
                                # part sizes can lag the ledger.  Never lower it -
                                # that would make the bar jump backwards when one
                                # part finishes while another still has data in
                                # flight.
                                ledger.raise_to(sum(p.downloaded_size for p in parts))

                        try:
                            futures = {pool.submit(_run_part, p): p for p in pending_parts}
                            for future in as_completed(futures):
                                part = futures[future]
                                try:
                                    if not future.result():
                                        failed_parts.append(part)
                                except Exception as exc:
                                    self._print(f"[red]Part {part.index} error: {exc}")
                                    failed_parts.append(part)
                        finally:
                            # Every future has been collected (or the transfer was
                            # abandoned); the executor has nothing left to own.
                            pool.shutdown(wait=False)

                    completed = max(
                        ledger.completed, sum(p.downloaded_size for p in parts)
                    )
                    if progress is not None and task_id is not None:
                        progress.update(
                            task_id, completed=completed, total=total_size
                        )

                    ledger.report(force=True)
                    self._timeline.mark("transferred")

                if self._ctl_cancelled(control):
                    self._save_resume_state(state_mgr, url, total_size, _state_parts(), effective_threads, entity_guard, layout=layout)
                    self.last_error = "Cancelled"
                    self._print(
                        "[yellow]Download cancelled. State saved for resume.[/yellow]"
                    )
                    self._log_timeline(url, "cancelled")
                    return False

                if range_state.unusable:
                    # The byte-range plan does not describe what the server is
                    # actually serving.  Everything derived from it — part
                    # offsets, part files, resume state — is now meaningless, so
                    # discard it and fetch the entity as one stream, which reads
                    # the authoritative size straight from the response.
                    self._print(
                        "[yellow]⚠ Server does not honour byte ranges for this "
                        "file — switching to a single stream.[/yellow]"
                    )
                    _stop_checkpoint()
                    for stale in parts:
                        stale.path.unlink(missing_ok=True)
                    state_mgr.delete()
                    # The ranged plan is void; the record must say what actually
                    # produced the file.
                    self._report_state.update(strategy="single-stream", parts=[])
                    try:
                        # The plan was abandoned: reset the shared counter so the
                        # bar restarts at zero instead of sitting at the bytes
                        # the discarded parts had collected.
                        ledger.reset(0)
                        ok = self.single_thread_download(
                            transfer_url, file_path, ledger, control=control,
                            meter=self._meter,
                            verify_checksum=verify_checksum,
                            expected_hash=expected_hash or "",
                            expected_size=total_size,
                        )
                        self._timeline.mark("done")
                        self._log_timeline(url, "ok (single-stream fallback)")
                        return ok
                    finally:
                        DownloadContext.clear()

                if failed_parts:
                    self._save_resume_state(state_mgr, url, total_size, _state_parts(), effective_threads, entity_guard, layout=layout)
                    self.last_error = (
                        self.last_error
                        or f"{len(failed_parts)} part(s) failed — will resume on retry"
                    )
                    self._print(
                        f"[bold red]{len(failed_parts)} part(s) failed. "
                        "Re-run to resume."
                    )
                    return False

                if not all(p.is_complete for p in parts):
                    self._save_resume_state(state_mgr, url, total_size, _state_parts(), effective_threads, entity_guard, layout=layout)
                    self.last_error = self.last_error or "Some parts incomplete — will resume on retry"
                    self._print("[bold red]Some parts incomplete. Re-run to resume.")
                    return False

            # Every part claims to be full.  Prove the layout before assembling
            # it: the parts are the only place a byte can be at the wrong
            # offset while the total still adds up.
            if self.config.verify_size and len(parts) > 1:
                self._notify_status(status_callback, "VERIFYING")
                layout_ok, layout_err = self._verify_part_layout(
                    transfer_url, parts, total_size
                )
                if not layout_ok:
                    _stop_checkpoint()
                    # The bytes on disk failed the server cross-check.  Do not
                    # leave a full-sized wrong file path behind where a user or
                    # another program could mistake it for a finished download;
                    # keep only the state marker so a retry starts cleanly.
                    try:
                        if layout == "direct":
                            file_path.unlink(missing_ok=True)
                        else:
                            for part in parts:
                                part.path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    self._save_resume_state(
                        state_mgr, url, total_size, _state_parts(), effective_threads,
                        entity_guard, layout=layout,
                    )
                    self.last_error = layout_err
                    self._print(f"[bold red]{layout_err}")
                    self._log_timeline(url, "layout-mismatch")
                    if trusted_checksum and entity_guard.changed:
                        self._print(
                            "[yellow]Ranged responses conflicted; retrying as "
                            "one continuous stream so the trusted checksum can "
                            "verify the authoritative entity.[/yellow]"
                        )
                        self._cleanup_stale_download_artifacts(file_path, None)
                        ledger.reset(0)
                        self.last_error = ""
                        self._report_state.update(
                            strategy="single-stream", parts=[], segments=[],
                            validation="", checksum_verified=False,
                            structural_verified=False,
                        )
                        try:
                            ok = self.single_thread_download(
                                transfer_url, file_path, ledger, control=control,
                                meter=self._meter,
                                verify_checksum=verify_checksum,
                                expected_hash=expected_hash or "",
                                expected_size=total_size,
                            )
                            self._timeline.mark("done")
                            self._log_timeline(
                                url,
                                "ok (single-stream fallback after layout conflict)"
                                if ok else "failed",
                            )
                            return ok
                        finally:
                            DownloadContext.clear()
                    return False

            # Freeze the per-segment accounting here: after a legacy merge the
            # part files are deleted, and their sizes are the only record of
            # what each segment actually delivered.
            self._report_state["segments"] = [
                SegmentReport(
                    index=p.index, start=p.start, end=p.end,
                    expected=p.size, written=p.downloaded_size,
                    complete=p.is_complete,
                )
                for p in parts
            ]
            if self._ctl_cancelled(control):
                self.last_error = "Cancelled"
                self._print(
                    "[yellow]Download cancelled before final assembly. "
                    "State saved for resume.[/yellow]"
                )
                self._save_resume_state(
                    state_mgr, url, total_size, _state_parts(), effective_threads,
                    entity_guard, layout=layout,
                )
                self._log_timeline(url, "cancelled")
                return False

            if layout == "direct":
                # Bytes already live at their final offsets.  The completion
                # gate below reads the destination itself, so no extra
                # full-file copy is needed.
                ok, merge_err = True, ""
            else:
                self._notify_status(status_callback, "MERGING")
                self._timeline.mark("merge")
                merge_expected = total_size if self.config.verify_size else 0
                ok, merge_err = merge_parts(
                    parts, file_path, self.config.buffer_size,
                    expected_size=merge_expected,
                    should_stop=lambda: self._ctl_cancelled(control),
                )
                if not ok:
                    self._save_resume_state(
                        state_mgr, url, total_size, _state_parts(), effective_threads,
                        entity_guard, layout=layout,
                    )
                    if self._ctl_cancelled(control):
                        self.last_error = "Cancelled"
                        self._print(
                            "[yellow]Download cancelled during merge. "
                            "Parts preserved for resume.[/yellow]"
                        )
                        self._log_timeline(url, "cancelled")
                        return False
                    self.last_error = merge_err
                    self._print(f"[red]{merge_err}. Parts preserved for retry.")
                    self._log_timeline(url, "merge-failed")
                    return False

            if verify_checksum and expected_hash:
                self._notify_status(status_callback, "VERIFYING")
                self._timeline.mark("verify")
                # A malformed hash is the *user's* problem, not the file's:
                # report it and leave the download in place.
                try:
                    algorithm = detect_hash_algorithm(expected_hash)
                except ValueError as exc:
                    self.last_error = str(exc)
                    self._print(f"[red]{exc}")
                    self._log_timeline(url, "hash-unsupported")
                    return False
                self._print(f"[cyan]Verifying {algorithm.upper()} checksum...")

            # Single completion gate.  Everything above proved that the parts
            # are complete and correctly placed; this proves the *file on disk*
            # is what the server declared before the download is allowed to
            # report success.  The checksum (when the user supplied one) is
            # folded into the same gate so there is exactly one place that
            # decides "trustworthy".
            output_ok, output_err = self._validate_output(
                file_path,
                total_size if self.config.verify_size else 0,
                expected_hash if (verify_checksum and expected_hash) else "",
            )
            self._report_state["validation"] = (
                "passed" if output_ok else (output_err or "rejected")
            )
            self._report_state["checksum_verified"] = bool(
                output_ok and verify_checksum and expected_hash
            )
            self._report_state["structural_verified"] = bool(
                output_ok and self.config.verify_size and total_size > 0
            )
            if not output_ok:
                self.last_error = output_err
                self._print(f"[bold red]{output_err}")
                # Legacy parts are still on disk, so a retry can resume.  A
                # direct file that failed the completion gate is not safe to
                # resume: its checksum or length is already known to be wrong,
                # so discard both it and its sidecar and start clean next time.
                _stop_checkpoint()
                try:
                    file_path.unlink(missing_ok=True)
                except OSError:
                    pass
                if layout == "parts":
                    self._save_resume_state(
                        state_mgr, url, total_size, _state_parts(), effective_threads,
                        entity_guard, layout=layout,
                    )
                else:
                    state_mgr.delete()
                if trusted_checksum and entity_guard.changed:
                    # Ranged responses came from conflicting validators and
                    # the trusted checksum rejected their combination.  Retry
                    # once as one continuous stream; only the same trusted hash
                    # can let that retry succeed.
                    self._print(
                        "[yellow]Ranged responses conflicted and the checksum "
                        "did not match - retrying as one continuous stream."
                        "[/yellow]"
                    )
                    self._cleanup_stale_download_artifacts(file_path, None)
                    ledger.reset(0)
                    self.last_error = ""
                    self._report_state.update(
                        strategy="single-stream", parts=[], segments=[],
                        validation="", checksum_verified=False,
                        structural_verified=False,
                    )
                    try:
                        ok = self.single_thread_download(
                            transfer_url, file_path, ledger, control=control,
                            meter=self._meter,
                            verify_checksum=verify_checksum,
                            expected_hash=expected_hash or "",
                            expected_size=total_size,
                        )
                        self._timeline.mark("done")
                        self._log_timeline(
                            url,
                            "ok (single-stream fallback after checksum conflict)"
                            if ok else "failed",
                        )
                        return ok
                    finally:
                        DownloadContext.clear()
                self._log_timeline(url, "output-invalid")
                return False
            if verify_checksum and expected_hash:
                self._print("[green]✓ Checksum verified!")

            # Stop checkpointing before the resume sidecar is removed, or a
            # timer firing in the next few milliseconds could recreate it for
            # a download that is already complete.
            _stop_checkpoint()
            if layout == "parts":
                for part in parts:
                    part.path.unlink(missing_ok=True)
            state_mgr.delete()
            self._print(f"[bold green]✓ Saved: {file_path}")
            self._timeline.mark("done")
            self._log_timeline(url, "ok")
            return True

        finally:
            _stop_checkpoint()
            # A direct layout pre-creates the destination so workers can open
            # disjoint offsets.  If no byte ever landed (disk error, immediate
            # cancellation, probe fallback), that zero-length file is a temp
            # artefact, not a download worth resuming.
            if layout == "direct":
                try:
                    if (
                        file_path.exists()
                        and file_path.stat().st_size == 0
                        and not state_path.exists()
                    ):
                        # No resume sidecar was written either.  A real failed
                        # download keeps its sidecar so Remove can clean it up.
                        file_path.unlink(missing_ok=True)
                except OSError:
                    pass
            DownloadContext.clear()


def download_file(
    url: str,
    directory: Path,
    config: AppConfig,
    session_manager: Optional[SessionManager] = None,
    console_print: Optional[Callable[..., None]] = None,
    verify_checksum: bool = False,
    expected_hash: Optional[str] = None,
    control=None,
    pre_analysis=None,
    path_callback: Optional[Callable[[str], None]] = None,
    smart_callback: Optional[Callable[[str], None]] = None,
) -> bool:
    """Convenience wrapper used by the batch/CLI layers."""
    controller = DownloadController(config, session_manager, console_print)
    return controller.download_file(
        url, directory, verify_checksum, expected_hash, control=control,
        pre_analysis=pre_analysis, path_callback=path_callback,
        smart_callback=smart_callback,
    )
