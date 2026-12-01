"""Which files on disk belong to a single download task.

One definition, because two callers must agree on it:

* ``ui/common.py::TaskManager._cleanup_task_files`` removes the temporary
  artifacts of a task that was cancelled or failed.
* ``projects/deletion.py`` removes the final file *and* its artifacts when the
  user explicitly deletes a project together with its downloads.

If those two drifted apart, one of them would start leaving orphans behind —
partial ``.part3`` files nobody owns, or worse, a cleanup that stopped matching
and quietly stopped working.

Ownership
---------
The resume sidecar (``<base>.dlstate``) is N13's own ownership marker.  A
direct-layout download keeps its partial bytes in *the destination file itself*
and writes a state file next to it, so "a destination file exists" alone never
proves a download is complete.  Cleanup therefore reads the sidecar before it
touches the base file, and deletes the sidecar last: if anything is locked, the
next attempt can still identify the whole family.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

# Sidecars the engine writes next to the final file.  ``core/parts.py`` produces
# ``<name>.<ext>.partN``; merge and state files add the rest.  Kept as a suffix
# alternation so it can be appended to an escaped base name.
ARTIFACT_SUFFIX_PATTERN = r"\.(part\d+|repart-[0-9a-f]+-\d+|tmp|merging|dlstate)$"

ARTIFACT_SUFFIX_RE = re.compile(ARTIFACT_SUFFIX_PATTERN, re.IGNORECASE)

# Same value as ``AppConfig.state_extension``.  Kept here as the fallback for
# callers (and older state files) that do not carry the config.
STATE_EXTENSION = ".dlstate"


def task_base_path(
    resolved_path: str = "",
    directory: str = "",
    filename: str = "",
    label: str = "",
) -> Optional[Path]:
    """The final destination file of a task, or ``None`` when it is unknown.

    Prefers ``resolved_path`` — the engine's post-unique-name answer — and falls
    back to ``directory/filename``.  Never guesses a directory: an empty
    ``directory`` yields ``None`` rather than the process working directory,
    which would scope a delete to somewhere the task never wrote.
    """
    if resolved_path:
        return Path(str(resolved_path))
    name = str(filename or label or "")
    if not name or not directory:
        return None
    return Path(str(directory)) / name


def state_path_for(base: Path) -> Path:
    """The resume sidecar belonging to *base*.

    Mirrors ``Path.with_suffix(suffix + state_extension)`` used by the engine:
    ``file.bin`` -> ``file.bin.dlstate``, ``file`` -> ``file.dlstate``.
    """
    return Path(str(base) + STATE_EXTENSION)


def _artifact_matcher(base_name: str):
    try:
        return re.compile(r"^" + re.escape(base_name) + ARTIFACT_SUFFIX_PATTERN, re.IGNORECASE)
    except re.error:  # pragma: no cover - re.escape cannot produce an invalid pattern
        return None


def iter_artifacts(base: Path) -> Iterator[Path]:
    """Temporary siblings of *base*.  Never yields *base* itself."""
    try:
        if not base.parent.is_dir():
            return
    except OSError:
        return
    matcher = _artifact_matcher(base.name)
    if matcher is None:
        return
    try:
        entries = list(base.parent.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_file() and matcher.match(entry.name):
                yield entry
        except OSError:
            continue


def read_state_file(state_file: Path) -> Optional[Dict[str, Any]]:
    """Parse an N13 resume sidecar, or ``None`` when it is not one.

    Only the fields cleanup depends on are validated.  A file that merely
    happens to end in ``.dlstate`` but does not describe an N13 download is
    never treated as owned, so it can never make cleanup delete something else.
    """
    try:
        raw = state_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    url = data.get("url")
    total = data.get("total_size")
    parts = data.get("parts")
    if not isinstance(url, str) or not url:
        return None
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        return None
    if not isinstance(parts, list):
        return None
    return data


def read_state(base: Path) -> Optional[Dict[str, Any]]:
    """Parse the resume sidecar belonging to *base*, if there is one."""
    return read_state_file(state_path_for(base))


def _state_entry(base: Path, sidecars: List[Path]) -> Optional[Path]:
    wanted = state_path_for(base).name.casefold()
    for entry in sidecars:
        if entry.name.casefold() == wanted:
            return entry
    return None


def incomplete_cleanup_plan(base: Path) -> List[Path]:
    """Ordered files an incomplete task owns, ready for deletion.

    * The destination file is included **only** when the task's own state
      sidecar says its partial bytes live there (``layout == "direct"``).  A
      complete file — or a file an unrelated program created — is never put on
      this plan.
    * Sidecars (``.partN`` / ``.tmp`` / ``.merging``) come next.
    * The state sidecar is last, so a locked file leaves the ownership marker
      in place for a future cleanup instead of stranding the whole family.
    """
    sidecars = list(iter_artifacts(base))
    state = _state_entry(base, sidecars)
    layout = ""
    total = 0
    if state is not None:
        data = read_state_file(state)
        if data is not None:
            layout = str(data.get("layout") or "parts")
            total = int(data.get("total_size") or 0)
    plan: List[Path] = []
    if layout == "direct" and total > 0:
        try:
            if base.is_file():
                plan.append(base)
        except OSError:
            pass
    plan.extend(entry for entry in sidecars if entry != state)
    if state is not None:
        plan.append(state)
    return plan


def deletion_plan(base: Path) -> List[Path]:
    """The final file plus every artifact — for an explicit, user-requested delete.

    Ordered final-file-last so that an interrupted delete leaves the artifacts
    gone and the real file present, rather than the reverse: a missing partial
    costs nothing, a missing final file costs a re-download.
    """
    plan: List[Path] = []
    try:
        if base.is_file():
            plan.append(base)
    except OSError:
        pass
    plan = list(iter_artifacts(base)) + plan
    return plan


def iter_state_files(directory: Path) -> Iterator[Path]:
    """Non-recursive iterator over ``*.dlstate`` files in *directory*."""
    try:
        if not directory.is_dir():
            return
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_file() and entry.name.casefold().endswith(STATE_EXTENSION):
                yield entry
        except OSError:
            continue


def base_from_state_file(state_file: Path) -> Optional[Path]:
    """Inverse of :func:`state_path_for`, or ``None`` for an empty stem."""
    name = state_file.name
    if not name.casefold().endswith(STATE_EXTENSION):
        return None
    stem = name[: -len(STATE_EXTENSION)]
    if not stem:
        return None
    return state_file.parent / stem


def _parts_stay_in(directory: Path, data: Dict[str, Any]) -> bool:
    """Whether every part path the state names lives in *directory*."""
    try:
        wanted = str(directory.resolve()).casefold()
    except OSError:
        wanted = str(directory).casefold()
    for part in data.get("parts") or []:
        if not isinstance(part, dict):
            return False
        raw = part.get("path")
        if not isinstance(raw, str) or not raw:
            return False
        try:
            parent = str(Path(raw).parent.resolve()).casefold()
        except OSError:
            parent = str(Path(raw).parent).casefold()
        if parent != wanted:
            return False
    return True


def _same_path(left: Path, right: Path) -> bool:
    try:
        return str(left.resolve()).casefold() == str(right.resolve()).casefold()
    except OSError:
        return str(left).casefold() == str(right).casefold()


def orphan_state_plan(
    state_file: Path,
    owned_base: Optional[Path] = None,
) -> Optional[List[Path]]:
    """Deletion plan for an unowned, N13-owned state family, or ``None``.

    Conservative by construction:

    * the sidecar must parse as an N13 resume state;
    * every part path in it must sit in the state file's own directory;
    * when the state layout is ``direct`` and the destination is *full-sized*,
      nothing is returned — a full-size file could be the user's completed
      download, and guessing wrong would delete it;
    * the destination file is only ever planned for a direct layout whose file
      is clearly a partial (smaller than the declared length) or missing.
    """
    data = read_state_file(state_file)
    if data is None:
        return None
    base = base_from_state_file(state_file)
    if base is None:
        return None
    if owned_base is not None and _same_path(base, owned_base):
        return None
    if not _parts_stay_in(base.parent, data):
        return None

    layout = str(data.get("layout") or "parts")
    total = int(data.get("total_size") or 0)
    if layout == "direct":
        if total <= 0:
            # A direct-layout state always declares a length.  Without one the
            # file's role cannot be proven, so leave the family untouched.
            return None
        try:
            if base.is_file() and base.stat().st_size >= total:
                # Could be a finished file: leave the whole family alone.
                return None
        except OSError:
            return None
    return incomplete_cleanup_plan(base)
