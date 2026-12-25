"""DownloadController orchestration and public convenience wrapper."""

from __future__ import annotations

import threading
import time
from concurrent.futures import as_completed, wait as futures_wait
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from config.settings import AppConfig
from core.budget import ConnectionMeter, sync_connection_budget
from core.context import DownloadContext
from core.download_engine.constants import log
from core.download_engine.integrity import (
    _EntityGuard,
    _RangeState,
    _resume_validator_verdict,
)
from core.download_engine.network import NetworkMixin
from core.download_engine.reporting import ReportingMixin
from core.download_engine.response import _new_part_pool
from core.download_engine.resume import ResumeMixin
from core.download_engine.resume_helpers import (
    _carry_direct_coverage,
    _fallback_filename,
    _parts_within_directory,
)
from core.download_engine.single_stream import SingleStreamMixin
from core.download_engine.transfers import TransferMixin
from core.download_engine.types import (
    DownloadReport,
    DownloadTimeline,
    SegmentReport,
)
from core.errors import redact_secrets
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
from core.rate_limit import get_origin_rate_limiter
from core.server_intelligence import get_server_profiles, origin_key
from core.session import SessionManager
from core.speed import SpeedTracker
from core.state import DownloadState
from core.throttle import (
    BandwidthLimiter,
    get_global_limiter,
    sync_limiter_from_config,
)
from core.utils import (
    detect_hash_algorithm,
    fit_filename,
    format_size,
    unique_filepath,
)
from ui.progress import create_download_progress


class DownloadController(
    ReportingMixin,
    ResumeMixin,
    NetworkMixin,
    TransferMixin,
    SingleStreamMixin,
):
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
        boost_mode: str = "",
        boost_callback: Optional[Callable[[dict], None]] = None,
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
                path_callback, smart_callback, boost_mode, boost_callback,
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
        boost_mode: str = "",
        boost_callback: Optional[Callable[[dict], None]] = None,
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
            _early_boost_mode = str(boost_mode or "").strip().lower()
            _early_boost = bool(
                _early_boost_mode == "boost"
                or (
                    _early_boost_mode in ("", "auto")
                    and bool(getattr(self.config, "boost_auto", False))
                )
            )
            if _early_boost and boost_callback is not None:
                try:
                    boost_callback(
                        {
                            "active": False,
                            "state": "fallback",
                            "combined_speed_bps": 0,
                            "combined_bytes": 0,
                            "connections": [],
                            "failed": [],
                            "reason": "range_unsupported",
                        }
                    )
                except Exception:
                    pass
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

        # ---- Optional Multi-Internet Boost --------------------------------
        # This block is inert for every ordinary download: no discovery, no
        # socket work and no extra status events unless Boost was explicitly
        # requested for this task or the automatic setting is enabled.
        boost_router = None
        _boost_mode = str(boost_mode or "").strip().lower()
        boost_requested = False
        router_mode = "auto"
        if _boost_mode == "boost":
            boost_requested = True
            router_mode = "boost"
        elif _boost_mode in ("", "auto"):
            if bool(getattr(self.config, "boost_auto", False)):
                boost_requested = True
                router_mode = "auto"

        boost_worker_capacity = 1
        boost_split_floor = 128 * 1024
        if boost_router is None and boost_requested:
            if governor is not None and optimizer is not None:
                boost_worker_capacity = max(1, int(optimizer.connection_limit))
            else:
                boost_worker_capacity = max(
                    len(pending_parts), int(getattr(self.config, "num_threads", 1) or 1)
                )
            try:
                boost_split_floor = int(
                    build_split_floor(
                        part_min_size,
                        int(getattr(self.config, "min_part_size", 0) or 0),
                    )
                )
            except Exception:
                boost_split_floor = 128 * 1024
            pending_bytes = sum(
                max(0, p.size - min(max(0, p.written), p.size))
                for p in pending_parts
            )
            can_boost = bool(
                supports_range
                and total_size > 0
                and layout == "direct"
                and pending_parts
                and boost_worker_capacity >= 2
                and (
                    len(pending_parts) >= 2
                    or pending_bytes >= 2 * max(64 * 1024, boost_split_floor)
                )
            )
            fallback_reason = ""
            if not can_boost:
                fallback_reason = "unsupported"
            else:
                from core.multi_internet import create_boost_router

                try:
                    boost_router = create_boost_router(
                        config=self.config,
                        session_manager=self.session,
                        url=transfer_url,
                        mode=router_mode,
                        on_status=boost_callback,
                        log=self._print,
                    )
                except Exception as exc:
                    try:
                        self._print(
                            f"[dim]Multi-Internet Boost unavailable ({exc}).[/dim]"
                        )
                    except Exception:
                        pass
                    boost_router = None
                if boost_router is None:
                    fallback_reason = "unavailable"
                else:
                    # Two paths need two active connections; respect the
                    # existing optimizer ceiling and never exceed it.
                    if (
                        governor is not None
                        and hasattr(governor, "set_max_active")
                        and governor.max_active < 2
                    ):
                        try:
                            governor.set_max_active(min(2, boost_worker_capacity))
                        except Exception:
                            pass
            if boost_router is None and boost_callback is not None:
                try:
                    boost_callback(
                        {
                            "active": False,
                            "state": "fallback",
                            "combined_speed_bps": 0,
                            "combined_bytes": 0,
                            "connections": [],
                            "failed": [],
                            "reason": fallback_reason or "unavailable",
                        }
                    )
                except Exception:
                    pass

        # Short-lived signed/redirected transfer URLs can expire after the
        # probe.  Boost workers share one refreshable destination: a 401/403/
        # 410 (or an HTML interstitial) triggers one bounded re-resolution of
        # the original URL and retries with the fresh destination.  Normal
        # downloads pass refresh_url=None and keep the existing behaviour.
        transfer_state = {
            "url": transfer_url,
            "lock": threading.Lock(),
            "fail_until": -1e9,
        }

        def _current_transfer_url() -> str:
            return str(transfer_state.get("url") or transfer_url)

        def _refresh_transfer_url(failed_url: str) -> str:
            with transfer_state["lock"]:
                current = _current_transfer_url()
                if current != failed_url:
                    return current
                if current == url:
                    # No redirect target to re-resolve; the original URL itself
                    # was rejected.
                    return ""
                now = time.monotonic()
                if now < float(transfer_state.get("fail_until", -1e9)):
                    return ""
                try:
                    from core.analyzer import analyze_url as _refresh_analyze

                    analysis = _refresh_analyze(url, self.config, self.session)
                    if not getattr(analysis, "ok", False):
                        transfer_state["fail_until"] = time.monotonic() + 2.0
                        return ""
                    candidate = str(getattr(analysis, "final_url", "") or "")
                    if not candidate or candidate == failed_url:
                        transfer_state["fail_until"] = time.monotonic() + 2.0
                        return ""
                    if not candidate.startswith(("http://", "https://")):
                        transfer_state["fail_until"] = time.monotonic() + 2.0
                        return ""
                    from core.security import validate_download_url

                    sec_ok, _sec_err = validate_download_url(
                        candidate, block_private=self.config.block_private_urls
                    )
                    if not sec_ok:
                        transfer_state["fail_until"] = time.monotonic() + 2.0
                        return ""
                except Exception:
                    transfer_state["fail_until"] = time.monotonic() + 2.0
                    return ""
                transfer_state["url"] = candidate
                self._transfer_url = candidate
                try:
                    self._print(
                        "[yellow]Transfer URL expired or changed - refreshed "
                        "the redirected destination.[/yellow]"
                    )
                except Exception:
                    pass
                return candidate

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
                    if (
                        boost_router is not None
                        and layout == "direct"
                        and pool_workers < 2
                        and boost_worker_capacity >= 2
                        and len(pending_parts) == 1
                    ):
                        # One resumed range can still be split by a second
                        # worker (tail stealing) when Boost is explicitly on.
                        pool_workers = 2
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
                                        _current_transfer_url() if boost_router is not None else transfer_url,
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
                                        boost_router=boost_router,
                                        refresh_url=_refresh_transfer_url if boost_router is not None else None,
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
                                            coordinator, control, probe_latency_s,
                                            boost_router=boost_router,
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
                                    _current_transfer_url() if boost_router is not None else transfer_url,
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
                                    boost_router=boost_router,
                                    refresh_url=_refresh_transfer_url if boost_router is not None else None,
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
                    if boost_router is not None:
                        transfer_url = _current_transfer_url()
                        try:
                            boost_router.emit_status(force=True)
                        except Exception:
                            pass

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
                    if boost_router is not None:
                        try:
                            boost_router.latch_fallback("range_unsupported")
                        except Exception:
                            pass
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
                        if boost_router is not None:
                            try:
                                boost_router.latch_fallback("layout_conflict")
                            except Exception:
                                pass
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
                    if boost_router is not None:
                        try:
                            boost_router.latch_fallback("checksum_conflict")
                        except Exception:
                            pass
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
    boost_mode: str = "",
    boost_callback: Optional[Callable[[dict], None]] = None,
) -> bool:
    """Convenience wrapper used by the batch/CLI layers."""
    controller = DownloadController(config, session_manager, console_print)
    return controller.download_file(
        url, directory, verify_checksum, expected_hash, control=control,
        pre_analysis=pre_analysis, path_callback=path_callback,
        smart_callback=smart_callback, boost_mode=boost_mode,
        boost_callback=boost_callback,
    )
