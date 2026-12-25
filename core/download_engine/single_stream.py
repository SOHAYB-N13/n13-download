"""Single-stream transfer mixin."""

from __future__ import annotations

import time
from contextlib import nullcontext
from pathlib import Path
from typing import Optional

import requests

from core.budget import ConnectionMeter
from core.context import DownloadContext
from core.download_engine.constants import (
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
    _content_range_span,
    _resume_validator_verdict,
)
from core.download_engine.retry import (
    _interruptible_sleep,
    _is_retryable_exception,
    _is_timeout_like,
    _retry_after_seconds,
    _retry_delay,
)
from core.download_engine.types import SegmentReport
from core.errors import friendly_error_message, redact_secrets
from core.progress import ProgressLedger
from core.server_intelligence import origin_key
from core.speed import SpeedTracker
from core.state import DownloadState
from core.utils import (
    build_browser_headers,
    is_html_error_response,
    safe_rename,
)
from ui.progress import create_download_progress


class SingleStreamMixin:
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
                        with open(tmp_path, mode, buffering=part_write_buffer()) as dest:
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
