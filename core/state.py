"""Persistent download state for resume.

Beyond the byte layout, the state records the *identity* of the resource it
belongs to (``ETag`` and ``Last-Modified``).  A resume that only compares the
URL and the total size will happily append the first half of yesterday's file
to the second half of today's when the publisher re-uploads a file of the same
length — the result is the right size and the wrong content.  The validators
are what make "these bytes are still the same bytes" a question the engine can
actually answer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from core.parts import DownloadPart


@dataclass
class ResumeState:
    """One saved download, as read back from disk."""

    url: str
    total_size: int
    num_threads: int
    parts: List[DownloadPart] = field(default_factory=list)
    etag: str = ""
    last_modified: str = ""
    layout: str = "parts"       # "parts" (.partN) | "direct" (final file) | "single" (.tmp)
    final_url: str = ""         # resolved transfer URL whose origin the partial belongs to

    def identity_matches(self, etag: str, last_modified: str) -> Optional[bool]:
        """Whether a freshly observed resource is the one this state belongs to.

        ``None`` means "cannot tell" — the state predates validator capture, or
        the server does not send them on ranged responses.  Callers treat that
        as "proceed", because refusing every resume from an older state file
        would strand perfectly good partial downloads.
        """
        if self.etag and etag:
            return self.etag == etag
        if self.last_modified and last_modified:
            return self.last_modified == last_modified
        return None


class DownloadState:
    def __init__(self, state_path: Path):
        self.state_path = state_path

    def save(
        self,
        url: str,
        total_size: int,
        parts: List[DownloadPart],
        num_threads: int,
        etag: str = "",
        last_modified: str = "",
        layout: str = "parts",
        final_url: str = "",
    ) -> None:
        """Persist state atomically.

        Uses a temporary file + rename so a crash mid-write never leaves a
        zero-byte or partial state file.  The entire serialisation is wrapped
        in a try/except: if json.dump raises (e.g. a non-serialisable path
        type slipped in) we clean up the temp file and raise so the caller
        knows the save failed rather than silently overwriting good state.
        """
        serialised_parts = []
        for p in parts:
            # A live direct-layout plan can be mutated by the dynamic
            # coordinator (split/shorten).  Take each snapshot under its own
            # lock so the sidecar never records a torn range or frontier.
            lock = getattr(p, "lock", None)
            try:
                if lock is not None:
                    with lock:
                        start, end = p.start, p.end
                        done = bool(p.done or p.is_complete)
                        shared = bool(p.shared)
                        written = p.snapshot()
                else:  # pragma: no cover - defensive for foreign part objects
                    start, end = p.start, p.end
                    done = bool(p.done or p.is_complete)
                    shared = bool(p.shared)
                    written = p.snapshot()
            except Exception:
                start, end = p.start, p.end
                done = bool(p.done or p.is_complete)
                shared = bool(p.shared)
                written = p.snapshot()
            serialised_parts.append({
                "index": p.index,
                "start": start,
                "end": end,
                "path": str(p.path),
                "done": done,
                "shared": shared,
                "written": written,
            })
        data = {
            "url": url,
            "total_size": total_size,
            "num_threads": num_threads,
            "etag": etag or "",
            "last_modified": last_modified or "",
            "layout": layout or "parts",
            "final_url": final_url or "",
            "parts": serialised_parts,
            "timestamp": datetime.now().isoformat(),
        }
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        try:
            tmp.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            tmp.replace(self.state_path)
        except Exception:
            # Clean up the temp file so we never leave a corrupt artefact.
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def load(self) -> Optional[ResumeState]:
        """Read and validate one resume sidecar.

        Corruption is common after a hard power loss or manual edit.  A state
        file that is merely syntactically valid is not trusted: every range
        boundary must be an integer inside the declared entity and the ranges
        must tile ``[0, total_size)`` exactly with no gap or overlap.  Invalid
        state returns ``None`` so the caller discards it and starts fresh
        instead of reusing stale part bytes at the wrong offsets.
        """
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None

            def _int(value, *, minimum=None, maximum=None):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError("not an integer")
                if minimum is not None and value < minimum:
                    raise ValueError("below minimum")
                if maximum is not None and value > maximum:
                    raise ValueError("above maximum")
                return value

            url = data.get("url")
            if not isinstance(url, str) or not url:
                return None
            total_size = _int(data.get("total_size"), minimum=0)
            layout = str(data.get("layout") or "parts")
            if layout not in ("parts", "direct", "single"):
                return None
            raw_parts = data.get("parts")
            if not isinstance(raw_parts, list):
                return None

            etag = data.get("etag") or ""
            last_modified = data.get("last_modified") or ""
            final_url = data.get("final_url") or ""
            if not isinstance(etag, str) or not isinstance(last_modified, str):
                return None
            if not isinstance(final_url, str):
                return None

            if layout == "single":
                # Single-stream sidecar stores entity identity only; the .tmp
                # file's own size is the authoritative downloaded prefix.  A
                # stray parts list here is corruption.
                if raw_parts:
                    return None
                num_threads = _int(data.get("num_threads", 1), minimum=1)
                return ResumeState(
                    url=url, total_size=total_size, num_threads=num_threads,
                    parts=[], etag=etag, last_modified=last_modified,
                    layout="single", final_url=final_url,
                )

            if total_size <= 0 or not raw_parts:
                return None
            num_threads = _int(data.get("num_threads", len(raw_parts)), minimum=1)
            parts: List[DownloadPart] = []
            seen_indexes = set()
            for raw in raw_parts:
                if not isinstance(raw, dict):
                    return None
                index = _int(raw.get("index"), minimum=0)
                start = _int(raw.get("start"), minimum=0, maximum=total_size - 1)
                end = _int(raw.get("end"), minimum=start, maximum=total_size - 1)
                path_value = raw.get("path")
                if not isinstance(path_value, str) or not path_value:
                    return None
                done = raw.get("done", False)
                if not isinstance(done, bool):
                    return None
                shared = raw.get("shared", False)
                if not isinstance(shared, bool):
                    return None
                size = end - start + 1
                written = _int(raw.get("written", 0), minimum=0, maximum=size)
                if index in seen_indexes:
                    return None
                seen_indexes.add(index)
                if layout == "direct" and not shared:
                    return None
                if layout == "parts" and shared:
                    return None
                parts.append(DownloadPart(
                    index=index, start=start, end=end,
                    path=Path(path_value), done=done, shared=shared,
                    written=written,
                ))

            ordered = sorted(parts, key=lambda part: part.start)
            if ordered[0].start != 0 or ordered[-1].end != total_size - 1:
                return None
            covered = 0
            for part in ordered:
                if part.start != covered:
                    return None
                covered = part.end + 1
            if covered != total_size:
                return None
            return ResumeState(
                url=url,
                total_size=total_size,
                num_threads=num_threads,
                parts=ordered,
                # Absent in state files written before validators were captured.
                etag=etag,
                last_modified=last_modified,
                layout=layout,
                final_url=final_url,
            )
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None

    def delete(self) -> None:
        if self.state_path.exists():
            self.state_path.unlink()
