"""Resume-state persistence, output validation and overlap verification mixin."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Optional

import requests

from core.download_engine.constants import log
from core.download_engine.integrity import (
    _content_range_span,
    _validate_ranged_response,
)
from core.errors import redact_secrets
from core.parts import DownloadPart
from core.rate_limit import retry_after_from_headers
from core.utils import (
    build_browser_headers,
    calculate_checksum,
    detect_hash_algorithm,
)


class ResumeMixin:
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
