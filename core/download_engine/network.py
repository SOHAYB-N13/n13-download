"""Request, throttling, scheduling and rate-limit helpers mixin."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Callable, Optional

import requests

from core.context import DownloadContext
from core.download_engine.constants import (
    STALL_TIMEOUT,
    _DOWNLOAD_TIMEOUT,
    _STARTUP_BUDGET_MARGIN,
    _STARTUP_TOTAL_BUDGET,
)
from core.download_engine.response import _response_socket
from core.download_engine.retry import _interruptible_sleep, _is_timeout_like
from core.server_intelligence import origin_key
from core.throttle import BandwidthLimiter, get_global_limiter
from core.utils import format_size


class NetworkMixin:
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
