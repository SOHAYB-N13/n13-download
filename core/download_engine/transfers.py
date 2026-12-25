"""Ranged part transfer mixin."""

from __future__ import annotations

import time
from typing import Optional

import requests
from rich.progress import Progress

from core.budget import ConnectionMeter
from core.context import DownloadContext
from core.download_engine.constants import (
    _PART_FLUSH_INTERVAL,
    _PART_WRITE_BATCH,
    _READ_SLICE,
    _RESUME_RETRY_BASE,
    _STALL_RETRY_DELAY,
    _STARTUP_MAX_ATTEMPTS,
    _STARTUP_MAX_BACKOFF,
    log,
    part_write_buffer,
)
from core.download_engine.integrity import (
    _EntityGuard,
    _RangeState,
    _content_range_span,
    _validate_ranged_response,
)
from core.download_engine.response import _iter_response_fragments
from core.download_engine.retry import (
    _interruptible_sleep,
    _is_retryable_exception,
    _is_timeout_like,
    _retry_after_seconds,
    _retry_delay,
)
from core.errors import friendly_error_message, redact_secrets
from core.parts import DownloadPart
from core.progress import ProgressLedger
from core.speed import SpeedTracker
from core.throttle import get_global_limiter
from core.utils import build_browser_headers, is_html_error_response


class TransferMixin:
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
        boost_router=None,
        refresh_url=None,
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
        refresh_count = 0

        def _try_refresh_url() -> bool:
            nonlocal url, refresh_count
            if refresh_url is None or refresh_count >= 2:
                return False
            try:
                candidate = refresh_url(url)
            except Exception:
                return False
            candidate = str(candidate or "")
            if not candidate or candidate == url:
                return False
            url = candidate
            refresh_count += 1
            return True

        for attempt in range(1, max_retries + 1):
            boost_route = None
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
                request_session = self.session.probe_session
                if boost_router is not None:
                    try:
                        boost_route = boost_router.choose_route()
                    except Exception:
                        boost_route = None
                    if (
                        boost_route is not None
                        and getattr(boost_route, "session", None) is not None
                    ):
                        request_session = boost_route.session
                        if not first_byte_seen:
                            # Window's blocking recv cannot be interrupted by
                            # shutdown() from another thread, so a Boost socket
                            # that never sends a body byte must time out on its
                            # own promptly; the other path keeps the transfer
                            # moving and the retry resumes from disk.
                            try:
                                timeouts = (
                                    timeouts[0],
                                    min(float(timeouts[1]), 2.5),
                                )
                            except Exception:
                                pass
                    else:
                        boost_route = None
                with self.smart_request(url, headers=headers, stream=True,
                                        timeout=timeouts,
                                        session=request_session) as response:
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
                    if response.status_code in (401, 403, 410):
                        # A signed redirect destination may have expired since
                        # the probe.  Re-resolve the original URL once/twice
                        # and retry the same range with the fresh destination.
                        if _try_refresh_url():
                            next_retry_delay = 0.05
                            continue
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
                        if _try_refresh_url():
                            next_retry_delay = 0.05
                            continue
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
                            part.path, dest_mode, buffering=part_write_buffer()
                        )
                        dest.seek(range_start)
                    else:
                        mode = (
                            "wb"
                            if existing == 0 and range_start == part.start
                            else "ab"
                        )
                        dest = open(part.path, mode, buffering=part_write_buffer())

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
                                    if boost_router is not None and boost_route is not None:
                                        try:
                                            boost_router.record_bytes(
                                                boost_route.path_id, chunk_len
                                            )
                                        except Exception:
                                            pass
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
                                        _stall_read = self._startup_timeouts(True, None)[1]
                                        if boost_route is not None:
                                            _stall_read = min(_stall_read, 2.5)
                                        self._tighten_read_timeout(
                                            response, _stall_read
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
                                        _stall_read = self._startup_timeouts(True, None)[1]
                                        if boost_route is not None:
                                            _stall_read = min(_stall_read, 2.5)
                                        self._tighten_read_timeout(
                                            response, _stall_read
                                        )
                                        self._fire_first_byte()
                                    bytes_remaining -= chunk_len
                                    ledger.add(chunk_len)
                                    speed_tracker.add(chunk_len)
                                    if boost_router is not None and boost_route is not None:
                                        try:
                                            boost_router.record_bytes(
                                                boost_route.path_id, chunk_len
                                            )
                                        except Exception:
                                            pass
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
                    if boost_router is not None and boost_route is not None:
                        try:
                            boost_router.mark_success(boost_route.path_id)
                        except Exception:
                            pass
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
                    if (
                        boost_router is not None
                        and boost_route is not None
                        and watchdog_reason in ("stall", "slow")
                    ):
                        try:
                            boost_router.mark_failure(
                                boost_route.path_id, watchdog_reason
                            )
                        except Exception:
                            pass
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
                if (
                    boost_router is not None
                    and boost_route is not None
                    and status is None
                ):
                    try:
                        boost_router.mark_failure(
                            boost_route.path_id,
                            "timeout" if _is_timeout_like(exc) else "network",
                        )
                    except Exception:
                        pass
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

    def _monitor_transfer(
        self, coordinator, control, probe_latency_s: float, boost_router=None
    ) -> None:
        """Run one watchdog tick for active direct-layout attempts."""
        if boost_router is not None:
            try:
                boost_router.emit_status(force=False)
            except Exception:
                pass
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
        if boost_router is not None:
            # With two paths, a stalled/slow socket on one path must not hold
            # the tail while the other path is still delivering.
            stall_abort = min(stall_abort, 2.5)
        coordinator.monitor_tick(
            stall_abort_s=stall_abort,
            probe_latency_s=lat,
            disk_slow_until=float(getattr(self, "_disk_slow_until", 0.0) or 0.0),
            shed_enabled=True,
            slow_min_age_s=1.2 if boost_router is not None else 2.5,
            abort_silent_single=bool(boost_router is not None),
        )
