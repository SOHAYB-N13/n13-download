"""Per-download reporting and metrics mixin."""

from __future__ import annotations

from typing import Any, Dict, Optional
from urllib.parse import urlparse

from core.download_engine.constants import log
from core.download_engine.types import DownloadReport, SegmentReport
from core.errors import redact_secrets


class ReportingMixin:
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

    #: Outcomes that mean the download did not finish - the reason is part of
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
