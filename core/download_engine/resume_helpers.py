"""Small helpers shared by resume and layout verification."""

from __future__ import annotations

from pathlib import Path
from typing import List

from core.parts import DownloadPart
from core.urls import looks_like_filename, url_filename


def _parts_within_directory(parts: List[DownloadPart], directory: Path) -> bool:
    """Reject resume state whose part files escape the download directory."""
    try:
        base = directory.resolve()
        for part in parts:
            part.path.resolve().relative_to(base)
    except (ValueError, OSError):
        return False
    return True


def _carry_direct_coverage(
    old_parts: List[DownloadPart], new_parts: List[DownloadPart],
    file_tail: int,
) -> None:
    """Copy proven byte coverage into a new direct-write range plan.

    Direct parts share the destination, so the bytes are already at their
    absolute offsets.  Only the *knowledge* of which prefixes are complete
    has to move: a new range keeps the contiguous prefix that the old ranges
    prove was written.  Anything not proven is re-downloaded.
    """
    intervals: list[tuple[int, int]] = []
    for part in old_parts:
        written = min(part.written, part.size)
        start = part.start
        end = min(start + written, part.end + 1, file_tail)
        if end > start:
            intervals.append((start, end))
    intervals.sort()
    merged: list[tuple[int, int]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    for part in new_parts:
        position = part.start
        while position <= part.end:
            covering = next(
                (span for span in merged if span[0] <= position < span[1]),
                None,
            )
            if covering is None:
                break
            position = covering[1]
        part.written = max(0, min(part.size, position - part.start))


def _fallback_filename(url: str) -> str:
    """Best-effort file name from a URL when the probe supplied none.

    One implementation, shared with the UI's display name and the engine's
    header-based resolver (see :func:`core.urls.url_filename`), so a URL whose
    filename lives in the query string cannot be named three different things
    in three places.  Only a *filename-shaped* answer is accepted here —
    ``url_filename`` falls back to the host, and a file called ``example.com``
    is less useful than the generic name.
    """
    name = url_filename(url)
    return name if name and looks_like_filename(name) else "download"
