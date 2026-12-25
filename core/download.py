"""Multi-threaded download engine (compatibility facade).

The implementation is split by responsibility into
:mod:`core.download_engine`.  This module preserves the historical import
surface (``from core.download import DownloadController, download_file`` and
the internal helpers/constants used by tests and tools).

Optimisation notes
==================
1.  **Socket buffer tuning** - set in :class:`core.session._OptimisedAdapter`
    via ``SO_RCVBUF`` / ``SO_SNDBUF`` (4 MB / 512 KB) so the TCP window
    can handle high-BDP links without stalling.

2.  **Lock-free cancellation** - ``DownloadContext._cancel_event`` is a
    :class:`threading.Event` whose ``is_set()`` is lock-free in the hot
    download loop.

3.  **Progress batching** - each worker accumulates bytes locally and
    flushes to shared state only when a threshold is crossed.

4.  **Progress callback throttle** - external callbacks (GUI, CLI) are
    limited to ~20 Hz so they never become the bottleneck.

5.  **Thread pool reuse** - each download owns a scoped executor; see
    :func:`core.download_engine.response._new_part_pool`.

6.  **Content negotiation** - ``Accept-Encoding`` is *not* set in request
    headers, allowing urllib3 to negotiate gzip/deflate/brotli with the
    server.
"""

from __future__ import annotations

from core.download_engine.constants import (
    STALL_TIMEOUT,
    _CALLBACK_INTERVAL,
    _DOWNLOAD_TIMEOUT,
    _FATAL_STATUS,
    _PART_FLUSH_INTERVAL,
    _PART_WRITE_BATCH,
    _PART_WRITE_BUFFER,
    _PROGRESS_FLUSH_INTERVAL,
    _PROGRESS_FLUSH_THRESHOLD,
    _READ_SLICE,
    _RESUME_RETRY_BASE,
    _RETRYABLE_STATUS,
    _RETRY_AFTER_CAP,
    _STALL_RETRY_DELAY,
    _STARTUP_BUDGET_MARGIN,
    _STARTUP_MAX_ATTEMPTS,
    _STARTUP_MAX_BACKOFF,
    _STARTUP_RETRY_BASE,
    _STARTUP_RETRY_CAP,
    _STARTUP_TOTAL_BUDGET,
    log,
)
from core.download_engine.controller import DownloadController, download_file
from core.download_engine.integrity import (
    _EntityGuard,
    _RangeState,
    _content_range_span,
    _content_range_start,
    _content_range_total,
    _etag_is_strong,
    _header_ci,
    _parse_etag,
    _resume_validator_verdict,
    _validate_ranged_response,
)
from core.download_engine.response import (
    _iter_response_fragments,
    _new_part_pool,
    _response_socket,
)
from core.download_engine.resume_helpers import (
    _carry_direct_coverage,
    _fallback_filename,
    _parts_within_directory,
)
from core.download_engine.retry import (
    _interruptible_sleep,
    _is_retryable_exception,
    _is_timeout_like,
    _retry_after_seconds,
    _retry_delay,
)
from core.download_engine.types import (
    DownloadReport,
    DownloadTimeline,
    SegmentReport,
)

__all__ = [
    "DownloadController",
    "DownloadReport",
    "DownloadTimeline",
    "SegmentReport",
    "download_file",
]
