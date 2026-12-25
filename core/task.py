"""Unified download task model with a strict, validated state machine.

The previous architecture kept task state in a handful of boolean flags spread
across the engine (``DownloadContext._cancelled``, ``_paused``, part ``done``)
and the UI queue (``TaskState`` / ``_TaskRecord``).  This module is the single
source of truth for a download's lifecycle:

* Every transition is validated against an explicit transition table, so an
  illegal mutation raises :class:`TransitionError` instead of silently
  corrupting state.
* No scattered boolean flags — a task has exactly one ``status``.
* The model is UI-agnostic (no rich/pywebview imports) so the engine, the
  queue manager, the TUI and the GUI all share the same representation.
"""

from __future__ import annotations

import enum
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional

from core.speed import RateEstimator, SpeedSnapshot


class TaskStatus(str, enum.Enum):
    """Canonical download lifecycle states.

    ``str``-based so values can be serialised to JSON/SQLite and displayed
    directly.  ``COMPLETED.value == "Complete"`` and
    ``DOWNLOADING.value == "Downloading"`` match the legacy UI strings the
    front-end already understands.
    """

    QUEUED = "Queued"
    ANALYZING = "Analyzing"
    STARTING = "Starting"
    DOWNLOADING = "Downloading"
    PAUSED = "Paused"
    MERGING = "Merging"
    VERIFYING = "Verifying"
    COMPLETED = "Complete"
    FAILED = "Failed"
    CANCELLED = "Cancelled"
    REMOVED = "Removed"


# States that mean "still alive" for queue accounting (counts against the
# maximum number of simultaneous downloads).
ACTIVE_STATES = frozenset(
    {
        TaskStatus.ANALYZING,
        TaskStatus.STARTING,
        TaskStatus.DOWNLOADING,
        TaskStatus.MERGING,
        TaskStatus.VERIFYING,
        TaskStatus.PAUSED,
    }
)

# States that never progress further on their own.
TERMINAL_STATES = frozenset(
    {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.REMOVED}
)

# Legal transitions.  Key → set of statuses the task may move *to*.
_TRANSITIONS: Dict[TaskStatus, frozenset] = {
    TaskStatus.QUEUED: frozenset(
        {TaskStatus.ANALYZING, TaskStatus.CANCELLED, TaskStatus.REMOVED}
    ),
    TaskStatus.ANALYZING: frozenset(
        {TaskStatus.STARTING, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.REMOVED}
    ),
    TaskStatus.STARTING: frozenset(
        {TaskStatus.DOWNLOADING, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.REMOVED}
    ),
    TaskStatus.DOWNLOADING: frozenset(
        {
            TaskStatus.PAUSED,
            TaskStatus.MERGING,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.REMOVED,
        }
    ),
    TaskStatus.PAUSED: frozenset(
        {
            TaskStatus.DOWNLOADING,
            # A pause that survived a restart has no worker left to release, so
            # returning it to the waiting queue is the only way it can ever run
            # again.  A live pause resumes via DOWNLOADING instead.  See
            # docs/QUEUE.md §5.
            TaskStatus.QUEUED,
            TaskStatus.CANCELLED,
            TaskStatus.REMOVED,
        }
    ),
    TaskStatus.MERGING: frozenset(
        {TaskStatus.VERIFYING, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.REMOVED}
    ),
    TaskStatus.VERIFYING: frozenset(
        {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.REMOVED}
    ),
    TaskStatus.COMPLETED: frozenset({TaskStatus.QUEUED, TaskStatus.REMOVED}),
    TaskStatus.FAILED: frozenset({TaskStatus.QUEUED, TaskStatus.REMOVED}),
    TaskStatus.CANCELLED: frozenset({TaskStatus.QUEUED, TaskStatus.REMOVED}),
    TaskStatus.REMOVED: frozenset(),
}

# Statuses that mean "a worker was mid-transfer when the process died" and that
# therefore have to go back to the waiting queue on the next launch.
#
# PAUSED is deliberately absent: it is an explicit user decision, not an
# interruption, so it survives a restart *as PAUSED*.  A restored pause owns no
# worker, so resuming it means returning it to QUEUED.  See docs/QUEUE.md §5.
INTERRUPTED_STATES = ACTIVE_STATES - {TaskStatus.PAUSED}


def _now() -> float:
    return time.time()


class TransitionError(Exception):
    """Raised when a task is asked to make an illegal state transition."""


def is_active(status: TaskStatus) -> bool:
    return status in ACTIVE_STATES


def is_terminal(status: TaskStatus) -> bool:
    return status in TERMINAL_STATES


def normalize_status(value: Any) -> TaskStatus:
    """Coerce a stored/legacy status value into a canonical :class:`TaskStatus`.

    Legacy UI statuses from old queue files are mapped to their modern
    equivalent so persisted data from previous versions keeps loading.
    """
    if isinstance(value, TaskStatus):
        return value
    text = str(value or "").strip()
    lowered = text.lower()
    for member in TaskStatus:
        if member.value.lower() == lowered:
            return member
    legacy = {
        "stopping": TaskStatus.DOWNLOADING,  # was mid-cancel
        "stopped": TaskStatus.CANCELLED,     # was cancelled
    }
    return legacy.get(lowered, TaskStatus.QUEUED)


@dataclass
class DownloadTask:
    """Immutable-ish task record. Mutate only through the queue manager."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    url: str = ""
    filename: str = ""
    directory: str = ""
    label: str = ""
    # The project that owns this task.  An opaque id, never derived from a
    # project name — which is exactly what makes renaming a project safe.
    # Empty means "not yet assigned" and is normalised to the Default project
    # when the row is written, so a task can never be invisible to a
    # project-scoped view.
    project_id: str = ""

    total_size: int = 0
    downloaded_size: int = 0
    current_speed: float = 0.0
    average_speed: float = 0.0
    eta_seconds: Optional[float] = None

    status: TaskStatus = TaskStatus.QUEUED
    priority: int = 5                     # lower number = higher priority
    created_at: float = field(default_factory=_now)
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    retry_count: int = 0

    error: str = ""
    connections: int = 1
    checksum: str = ""
    content_type: str = ""
    server: str = ""
    supports_range: bool = False
    etag: str = ""
    last_modified: str = ""
    category: str = "General"
    autostart: bool = True
    # Optional per-download daily window ("HH:MM"; "" = unset) and a one-shot
    # request to shut down after this download's workload.  Both are persisted
    # so they survive a restart; the window is enforced by TaskManager using
    # the same daily wall-clock arithmetic as the global Scheduler.
    schedule_start: str = ""
    schedule_end: str = ""
    shutdown_when_done: bool = False
    speed_limit_bps: int = 0
    # Per-task connection override set by download rules ("" = inherit config).
    connection_mode: str = ""
    num_threads: int = 0
    # The resolved destination file path (after unique-name handling) once the
    # engine has computed it.  Used to scope temporary-artifact cleanup to the
    # exact files this task owns.
    resolved_path: str = ""
    # Live Smart-mode connection status ("4", "4->6") shown in the UI.
    smart_status: str = ""
    # Multi-Internet Boost choice for this task:
    #   ""       - inherit (legacy rows behave as automatic/off)
    #   "auto"   - automatic Boost (metered policy follows the setting)
    #   "boost"  - user explicitly accepted Boost for this download
    #   "normal" - user declined / Boost not offered for this download
    boost_mode: str = ""

    def __post_init__(self) -> None:
        # Defensive: callers (JSON rows, legacy files, tests) may pass a string
        # status; always coerce to the enum so serialisation and transitions
        # never see a raw string.
        self.status = normalize_status(self.status)
        try:
            self.priority = int(self.priority)
        except (TypeError, ValueError):
            self.priority = 5
        try:
            self.connections = max(1, int(self.connections))
        except (TypeError, ValueError):
            self.connections = 1
        # Throughput estimation is time-based, so it lives in a helper that is
        # not part of the dataclass fields (``asdict`` must stay serialisable).
        # ``object.__setattr__`` keeps this working even if a caller froze the
        # instance later on.
        object.__setattr__(self, "_rate", RateEstimator())
        # Normalise the optional window defensively: a value restored from an
        # older/hand-edited row must never keep a download queued forever.  A
        # malformed boundary is treated as unset (fail open), and two equal
        # boundaries collapse to no window rather than a permanently closed one.
        # The common no-schedule path does no import and no work, so task
        # creation keeps its original cost.
        if self.schedule_start or self.schedule_end:
            try:
                from core.scheduler import normalize_schedule_time

                try:
                    self.schedule_start = normalize_schedule_time(self.schedule_start)
                except ValueError:
                    self.schedule_start = ""
                try:
                    self.schedule_end = normalize_schedule_time(self.schedule_end)
                except ValueError:
                    self.schedule_end = ""
                if self.schedule_start and self.schedule_start == self.schedule_end:
                    self.schedule_end = ""
            except Exception:
                self.schedule_start = self.schedule_start or ""
                self.schedule_end = self.schedule_end or ""
        else:
            self.schedule_start = ""
            self.schedule_end = ""
        self.shutdown_when_done = bool(self.shutdown_when_done)
        _boost_mode = str(self.boost_mode or "").strip().lower()
        self.boost_mode = (
            _boost_mode if _boost_mode in ("", "auto", "boost", "normal") else ""
        )

    # ------------------------------------------------------------------ #
    # State machine
    # ------------------------------------------------------------------ #

    def can_transition(self, new_status: TaskStatus) -> bool:
        """Whether ``new_status`` is a legal next state."""
        return new_status in _TRANSITIONS.get(self.status, frozenset())

    def transition(self, new_status: TaskStatus, *, error: Optional[str] = None) -> None:
        """Move to ``new_status`` after validating the transition.

        Raises :class:`TransitionError` on illegal moves — callers must
        therefore only drive tasks through the documented lifecycle.
        """
        new_status = normalize_status(new_status)
        if new_status == self.status:
            return
        if not self.can_transition(new_status):
            raise TransitionError(
                f"task {self.id}: illegal transition {self.status.value} → {new_status.value}"
            )
        self.status = new_status
        if error is not None:
            self.error = error

    def force_status(self, new_status: TaskStatus, *, error: Optional[str] = None) -> None:
        """Unchecked status setter — reserved for crash recovery.

        The recovery scanner may find a task that was mid-flight when the
        process died; forcing it back to QUEUED is not a normal transition and
        intentionally bypasses the table.
        """
        self.status = normalize_status(new_status)
        if error is not None:
            self.error = error

    def requeue(self, *, reason: str = "") -> None:
        """Send a failed/cancelled/completed task back to the queue.

        The cumulative ``retry_count`` is intentionally preserved so callers
        (the queue manager's ``retry_task``) can increment it themselves.
        """
        if self.status not in (TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.COMPLETED):
            raise TransitionError(
                f"task {self.id}: cannot requeue from {self.status.value}"
            )
        self.status = TaskStatus.QUEUED
        self.error = reason
        self.completed_at = None
        self.started_at = None

    # ------------------------------------------------------------------ #
    # Convenience markers (all validate against the transition table)
    # ------------------------------------------------------------------ #

    def mark_queued(self) -> None:
        self.transition(TaskStatus.QUEUED)

    def mark_analyzing(self) -> None:
        self.transition(TaskStatus.ANALYZING)

    def mark_starting(self) -> None:
        self.transition(TaskStatus.STARTING, error="")
        if self.started_at is None:
            self.started_at = _now()

    def mark_downloading(self) -> None:
        self.transition(TaskStatus.DOWNLOADING)

    def mark_paused(self) -> None:
        self.transition(TaskStatus.PAUSED)

    def mark_merging(self) -> None:
        self.transition(TaskStatus.MERGING)

    def mark_verifying(self) -> None:
        self.transition(TaskStatus.VERIFYING)

    def mark_completed(self) -> None:
        self.transition(TaskStatus.COMPLETED, error="")
        self.completed_at = _now()
        self.current_speed = 0.0
        self.average_speed = 0.0
        self.eta_seconds = None

    def mark_failed(self, error: str) -> None:
        self.transition(TaskStatus.FAILED, error=error)
        self.completed_at = _now()
        self.current_speed = 0.0
        self.eta_seconds = None

    def mark_cancelled(self, error: str = "Cancelled") -> None:
        self.transition(TaskStatus.CANCELLED, error=error)
        self.completed_at = _now()
        self.current_speed = 0.0
        self.eta_seconds = None

    def mark_removed(self) -> None:
        self.transition(TaskStatus.REMOVED)

    # ------------------------------------------------------------------ #
    # Derived values
    # ------------------------------------------------------------------ #

    @property
    def percent(self) -> float:
        if self.total_size <= 0:
            return 0.0
        return min(100.0, max(0.0, self.downloaded_size / self.total_size * 100.0))

    @property
    def remaining_bytes(self) -> int:
        return max(0, self.total_size - self.downloaded_size)

    @property
    def elapsed_seconds(self) -> float:
        end = self.completed_at or _now()
        start = self.started_at or self.created_at
        return max(0.0, end - start)

    #: Seconds of *active transfer* required before an ETA is published.
    #: Before that the smoothed rate is still climbing from zero, so any
    #: remaining-time figure would be a wild overestimate.
    ETA_WARMUP_SECONDS = 1.5

    def update_speed(self, downloaded: int, now_mono: Optional[float] = None) -> None:
        """Set ``downloaded_size`` and refresh the rate-based readouts.

        ``downloaded`` is the number of bytes **successfully written**, fed by
        :class:`core.progress.ProgressLedger`.  Three deliberate properties:

        *   The value is clamped monotonic.  A lower number can only be an
            out-of-order delivery from a concurrent part (the ledger prevents
            those, and this clamp keeps a stray caller from rewinding the bar).
            Treating it as a restart — which the old code did — wiped the
            speed and the lifetime average mid-transfer.
        *   Rates come from a time-based estimator, so the smoothing is
            independent of how often this method is called.
        *   ``now_mono`` is accepted for deterministic tests; the estimator
            owns the clock, so it is only used to seed ``started_at`` here.
        """
        if now_mono is not None and self.started_at is None:
            # Tests drive the clock; keep elapsed-time accounting consistent.
            self.started_at = time.time()
        downloaded = max(0, int(downloaded))
        if downloaded < self.downloaded_size:
            downloaded = self.downloaded_size
        delta = downloaded - self.downloaded_size
        if delta:
            self._rate.add(delta)
        self.downloaded_size = downloaded
        self._apply_rates(self._rate.snapshot())

    def refresh_speed(self) -> None:
        """Re-evaluate the rate without new bytes.

        Called when a snapshot is taken, which is what makes an idle transfer
        decay to zero: with no progress callbacks the estimator would otherwise
        keep reporting its last value forever.  Only a task that is genuinely
        transferring may show a speed.
        """
        if self.status is not TaskStatus.DOWNLOADING:
            return
        self._apply_rates(self._rate.snapshot())

    def reset_progress(self) -> None:
        """Restart byte accounting after the engine abandons its plan.

        Only the single-stream fallback does this: the ranged parts are
        discarded and the file is fetched from byte 0 again.
        """
        self.downloaded_size = 0
        self._rate.reset()
        self.current_speed = 0.0
        self.average_speed = 0.0
        self.eta_seconds = None

    def reset_speed(self) -> None:
        """Forget the rate history but keep the byte position (retry/requeue)."""
        self._rate.reset(already_bytes=self.downloaded_size)
        self.current_speed = 0.0
        self.average_speed = 0.0
        self.eta_seconds = None

    def _apply_rates(self, snap: SpeedSnapshot) -> None:
        self.current_speed = snap.fast
        if snap.lifetime > 0:
            self.average_speed = snap.lifetime
        self.eta_seconds = self._eta_from(snap)

    def _eta_from(self, snap: SpeedSnapshot) -> Optional[float]:
        if self.total_size <= 0:
            # Unknown length: a percentage of "unknown" cannot produce a time.
            return None
        remaining = self.total_size - self.downloaded_size
        if remaining <= 0:
            return 0.0
        if self._rate.active_seconds < self.ETA_WARMUP_SECONDS:
            return None
        rate = snap.best_estimate
        if rate <= 0:
            return None
        return remaining / rate

    # ------------------------------------------------------------------ #
    # Serialisation
    # ------------------------------------------------------------------ #

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DownloadTask":
        """Rebuild a task from a dict (database row / JSON payload)."""
        allowed = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        clean = {k: v for k, v in data.items() if k in allowed}
        clean["status"] = normalize_status(clean.get("status", TaskStatus.QUEUED.value))
        return cls(**clean)
