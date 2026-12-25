"""Retry classification, backoff and interruptible sleep helpers."""

from __future__ import annotations

import random
import socket
import time
from typing import Optional

import requests

from config.settings import AppConfig
from core.context import DownloadContext
from core.errors import BlockedURLError
from core.rate_limit import retry_after_from_headers
from core.download_engine.constants import (
    _FATAL_STATUS,
    _RETRYABLE_STATUS,
    _RETRY_AFTER_CAP,
    _STARTUP_RETRY_BASE,
    _STARTUP_RETRY_CAP,
)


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
