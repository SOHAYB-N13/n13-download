"""Tuning constants and shared logger for the download engine.

Kept in one module so the compatibility facade (``core.download``) can
re-export the historical module-level names without duplicating values.
"""

from __future__ import annotations

import logging
import sys

# Progress flush threshold: local accumulation before hitting shared
# state (reduces lock contention). 256 KB is a good balance - frequent
# enough for responsive UI, infrequent enough to avoid lock storms.
_PROGRESS_FLUSH_THRESHOLD = 256 * 1024

# Max progress callback frequency (Hz).  20 Hz = every 50 ms.
_CALLBACK_INTERVAL = 0.05

# Longest a byte counter may go unflushed.  Without a time bound the UI only
# learned about data when the byte threshold was crossed, which on a slow link
# meant the bar sat still for tens of seconds and then jumped.
_PROGRESS_FLUSH_INTERVAL = 0.10

# Read slice and the pre-first-byte budget.
_READ_SLICE = 512 * 1024

# Shared direct-layout writes are accumulated from small streaming read
# fragments and flushed as one bounded batch (or after this interval on a slow
# link), so network-progress granularity stays fine while disk write/flush
# syscalls stay coarse.  ``part.written`` advances only at a flush, keeping the
# resume frontier durable and the steal frontier exact.
_PART_WRITE_BATCH = 512 * 1024
_PART_FLUSH_INTERVAL = 0.2

# Per-part write buffer (see the original core/download.py comment for the
# measured memory/throughput trade-off).
_PART_WRITE_BUFFER = 1024 * 1024

# Wall-clock cap for "connected but no body byte yet".
_STARTUP_TOTAL_BUDGET = 20.0
# How much longer than a single read the whole phase may take.
_STARTUP_BUDGET_MARGIN = 5.0
# Attempts allowed before the first byte.
_STARTUP_MAX_ATTEMPTS = 4
# Pre-first-byte backoff cap.
_STARTUP_MAX_BACKOFF = 1.0

# HTTP status codes that are worth retrying (transient/server-side).
_RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
# Status codes that mean "do not bother retrying" (client-side/permanent).
_FATAL_STATUS = frozenset(range(400, 500)) - _RETRYABLE_STATUS

# A server-supplied ``Retry-After`` is honoured, but never beyond this.
_RETRY_AFTER_CAP = 60.0

# Pre-first-byte retry budget.
_STARTUP_RETRY_BASE = 0.5
_STARTUP_RETRY_CAP = 2.0

# Pre-first-byte request timeouts (connect, read).
_DOWNLOAD_TIMEOUT = (30, 120)

# Longest a healthy transfer may go without receiving a single byte.
STALL_TIMEOUT = 20.0

# A stall is a transport hiccup, not a server rejection.
_STALL_RETRY_DELAY = 0.5

# A connection that dropped/reset after body bytes were written.
_RESUME_RETRY_BASE = 0.25

log = logging.getLogger("n13")


def part_write_buffer() -> int:
    """Return the per-part write buffer, honouring legacy facade overrides.

    ``tools/engine_bench.py`` historically patched
    ``core.download._PART_WRITE_BUFFER`` to A/B test buffer sizes.  The
    implementation now lives in this package, so read the facade attribute at
    runtime when it has been overridden.
    """
    facade = sys.modules.get("core.download")
    if facade is not None:
        value = getattr(facade, "_PART_WRITE_BUFFER", None)
        if isinstance(value, int):
            return value
    return _PART_WRITE_BUFFER



