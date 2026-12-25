"""Range validation and entity-identity guards."""

from __future__ import annotations

import threading
from typing import Optional

from core.server_intelligence import origin_key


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
