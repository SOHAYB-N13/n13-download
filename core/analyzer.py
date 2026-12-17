"""Smart URL analysis for the ANALYZING task state.

Wraps :func:`core.probe.probe_with_headers` and distils the result into the
metadata a :class:`core.task.DownloadTask` needs before it starts:
filename, size, content type, server, range support, ETag, Last-Modified,
HTTP status, and whether the response looks authenticated.  Runs once, in the
queue worker thread — never on the UI thread.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Dict, Optional
from urllib.parse import urlparse

from core.utils import get_filename_from_response, is_html_error_response

if TYPE_CHECKING:
    from config.settings import AppConfig
    from core.session import SessionManager


@dataclass
class Analysis:
    """Structured result of a pre-download URL analysis."""

    ok: bool = False
    total_size: int = 0
    supports_range: bool = False
    filename: str = ""
    content_type: str = ""
    server: str = ""
    etag: str = ""
    last_modified: str = ""
    status: int = 0
    auth_required: bool = False
    checksum_available: bool = False
    error: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    # Hand-off validation metadata: the ORIGINAL input URL this analysis
    # belongs to, and when it was produced (used by the duplicate-probe
    # fast path to confirm the result is still fresh and task-matching).
    url: str = ""
    probed_at: float = 0.0
    # Final URL after redirect resolution ("" when no redirect / probe failed).
    # Lets the transfer start at the resolved URL instead of re-traversing the
    # redirect chain.  Task-scoped; never trusted without re-validation.
    final_url: str = ""
    # Wall-clock seconds this analysis spent on the network.  The transfer
    # subtracts it from its own pre-first-byte budget so the two phases share
    # one overall deadline instead of adding up to ~33 s in the worst case.
    probe_seconds: float = 0.0

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "size": int(self.total_size or 0),
            "range": bool(self.supports_range),
            "filename": self.filename or "",
            "content_type": self.content_type or "",
            "server": self.server or "",
            "etag": self.etag or "",
            "last_modified": self.last_modified or "",
            "status": int(self.status or 0),
            "auth_required": bool(self.auth_required),
            "checksum_available": bool(self.checksum_available),
            "error": self.error or "",
        }


def _classify_content_type(content_type: str, url_path: str) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    return ct


def analyze_url(
    url: str,
    config: "AppConfig",
    session_manager: "SessionManager",
    timeout: Optional[float] = None,
    read_timeout: Optional[float] = None,
) -> Analysis:
    """Analyse *url* in a worker thread and return an :class:`Analysis`."""
    from core.probe import probe_with_headers

    result = Analysis(url=url, probed_at=time.time())
    started = time.monotonic()
    try:
        reachable, total, supports, filename, err, headers, final_url = probe_with_headers(
            url, config, session_manager, timeout, read_timeout
        )
    except Exception as exc:  # never leak a traceback to the UI
        result.error = str(exc)
        result.probe_seconds = time.monotonic() - started
        return result
    result.probe_seconds = time.monotonic() - started

    if not reachable:
        result.error = err or "Analysis failed"
        # Keep the resolved destination on failure too: if a probe was rate
        # limited at the final redirect target, the transfer fallback must use
        # (and be governed by) that final origin rather than bypassing its
        # cooldown through the redirect chain.
        result.final_url = final_url or ""
        return result

    result.ok = True
    result.final_url = final_url or ""
    result.total_size = int(total or 0)
    result.supports_range = bool(supports)
    result.filename = filename or get_filename_from_response(
        headers, url, url
    )
    result.headers = headers
    result.etag = (headers.get("ETag") or headers.get("etag") or "").strip()
    result.last_modified = (
        headers.get("Last-Modified") or headers.get("last-modified") or ""
    ).strip()
    result.server = (headers.get("Server") or headers.get("server") or "").strip()

    ct = _classify_content_type(
        headers.get("Content-Type", ""), urlparse(url).path
    )
    result.content_type = ct

    # 401/403 or a WWW-Authenticate header => auth required.
    www_auth = headers.get("WWW-Authenticate") or headers.get("www-authenticate")
    if www_auth:
        result.auth_required = True
        result.status = 401

    # Some hosts expose a checksum/size in headers (rare, but harmless to note).
    x_checksum = (
        headers.get("X-Checksum-MD5")
        or headers.get("X-Checksum-Sha256")
        or headers.get("X-File-MD5")
        or ""
    )
    result.checksum_available = bool(x_checksum)

    # Guard against HTML interstitials that slipped through the probe.
    if is_html_error_response(result.content_type, urlparse(url).path):
        result.ok = False
        result.error = (
            "Server returned an HTML page instead of the file "
            "(the link may be expired, region-blocked, or require a browser session)."
        )
    return result


# Canonical download categories shown in the Downloads navigation and used for
# the automatic destination subfolders.  "Other" is the explicit catch-all:
# unknown or ambiguous files are never left unclassified.
CATEGORY_ORDER = ["Images", "Videos", "Audio", "Documents", "Archives", "Other"]

# Stored categories from older versions are mapped for navigation/routing only;
# the database rows and existing file paths are never rewritten.
LEGACY_CATEGORY_ALIASES = {"Music": "Audio", "Programs": "Other", "General": "Other"}

DEFAULT_CATEGORY_EXTENSIONS = {
    # Images
    "Images": ["jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "tiff",
               "ico", "heic", "avif", "jfif"],
    # Videos
    "Videos": ["mp4", "mkv", "avi", "mov", "webm", "m4v", "flv", "ts",
               "mpeg", "mpg", "3gp", "wmv", "m2ts"],
    # Audio
    "Audio": ["mp3", "wav", "flac", "aac", "ogg", "m4a", "opus", "wma", "mid"],
    # Documents
    "Documents": ["pdf", "docx", "doc", "xlsx", "xls", "pptx", "ppt", "txt",
                  "rtf", "epub", "odt", "csv", "md", "odp", "ods"],
    # Archives
    "Archives": ["zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso",
                 "tgz", "tbz2", "cab", "zst"],
    # Everything else (installers, disk/data files, unknown types)
    "Other": ["exe", "msi", "apk", "dmg", "deb", "rpm", "jar", "pkg",
              "appimage", "bat", "sh", "bin", "dat", "db", "dll", "so",
              "dylib", "img", "part", "torrent"],
}


def normalize_category(category: str, default: str = "Other") -> str:
    """Normalise a legacy category name for the current vocabulary."""
    raw = str(category or "").strip()
    if not raw:
        return default
    if raw in LEGACY_CATEGORY_ALIASES:
        return LEGACY_CATEGORY_ALIASES[raw]
    return raw


def detect_category(
    filename: str,
    content_type: str = "",
    ext_map: Optional[Dict[str, list]] = None,
) -> str:
    """Map a filename/content-type to a download category.

    Extension matching is checked first, then the server-provided MIME type.
    Anything unknown or ambiguous is classified as ``Other``.  ``ext_map``
    optionally adds extensions from the configurable ``category_extensions``
    setting; legacy category keys are normalised onto the current vocabulary.
    """
    ext = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""

    ext_map = ext_map or {}
    merged: Dict[str, list] = {cat: list(exts) for cat, exts in DEFAULT_CATEGORY_EXTENSIONS.items()}
    for raw_cat, exts in ext_map.items():
        cat = normalize_category(raw_cat)
        custom = [str(e).lower().lstrip(".") for e in exts]
        base = merged.setdefault(cat, [])
        for e in custom:
            if e and e not in base:
                base.append(e)
    # Order: defaults first, then any custom category keys in insertion order.
    for cat, exts in merged.items():
        if ext and ext in exts:
            return cat

    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("image/"):
        return "Images"
    if ct.startswith("video/"):
        return "Videos"
    if ct.startswith("audio/"):
        return "Audio"
    if (
        ct in ("application/pdf", "application/msword", "application/rtf",
               "application/epub+zip", "application/vnd.ms-excel",
               "application/vnd.ms-powerpoint", "application/json", "application/xml")
        or ct.startswith("text/")
        or ct.startswith("application/vnd.openxmlformats-officedocument.")
        or ct.startswith("application/vnd.oasis.opendocument.")
    ):
        return "Documents"
    if ct in (
        "application/zip", "application/x-zip-compressed", "application/x-7z-compressed",
        "application/x-rar-compressed", "application/vnd.rar", "application/x-tar",
        "application/gzip", "application/x-gzip", "application/x-bzip2",
        "application/x-xz", "application/zstd", "application/x-compressed",
    ):
        return "Archives"
    return "Other"
