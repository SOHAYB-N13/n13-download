"""Web API — Python backend exposed to JavaScript via pywebview bridge."""

from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import threading
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from config.loader import config_dir, save_config
from config.settings import AppConfig
from core.errors import friendly_error_message, redact_secrets
from core.optimizer import normalise_mode
from core.session import SessionManager
from core.updater import UpdateController
from core.urls import canonical_url
from core.utils import normalize_url, validate_url
from ui.common import (
    DownloadRequest,
    TaskManager,
    TaskSnapshot,
    TaskState,
    human_size,
)
from ui.legacy import LegacyDownloadRunner
from ui.projects_api import ProjectsApiMixin

log = logging.getLogger("n13")

# Probe hand-off: how long a UI-probe result stays reusable for the queue's
# ANALYZING step (duplicate-probe elimination fast path).
_PROBE_CACHE_TTL = 60.0


def _mode_bucket(value) -> str:
    """Group a stored ``connection_mode`` for the usage statistics.

    History written before the modes were renamed still says ``smart``, and an
    empty value means "inherit the default" rather than a mode of its own.
    Normalising here keeps old history out of the ``inherit`` bucket instead of
    quietly reporting that nobody ever used the adaptive engine.
    """
    key = str(value or "").strip().lower()
    if not key:
        return "inherit"
    key = normalise_mode(key)
    return key if key in _MODE_BUCKETS else "inherit"


_MODE_BUCKETS = frozenset(
    {"auto", "balanced", "high_performance", "conservative", "manual"}
)


def _disk_usage_anchor(directory: str) -> str:
    """An existing path on the same volume as *directory*, or ``""``.

    ``psutil.disk_usage`` raises ``FileNotFoundError`` when the path is not
    there, and a download folder is frequently absent for ordinary reasons: it
    was deleted, renamed, lives on a USB disk that is unplugged, or on a network
    share that is offline.  The dashboard polls this every two seconds, so an
    escaping exception killed the whole refresh — and, because the caller uses
    ``Promise.all``, the download counters stopped updating too.

    Walking up to the nearest existing directory reports the free space of the
    volume the next download would actually land on.  ``""`` means no volume
    could be identified at all, which the caller reports as "unknown".
    """
    try:
        path = Path(directory).expanduser()
    except (TypeError, ValueError, OSError):
        return ""
    for candidate in (path, *path.parents):
        try:
            if candidate.is_dir():
                return str(candidate)
        except OSError:
            # A disconnected drive raises instead of returning False.
            continue
    return ""


class Api(ProjectsApiMixin):
    """Python API exposed to JavaScript via pywebview bridge.

    Every public method (except _-prefixed) is callable from JS as:
        await window.pywebview.api.methodName(args...)

    The project surface lives in :class:`ui.projects_api.ProjectsApiMixin` so this
    file stays a bridge instead of becoming a second service layer; pywebview
    sees one flat method set either way.
    """

    def __init__(
        self,
        config: AppConfig,
        session: SessionManager,
        *,
        auto_shutdown_power: Any = None,
    ) -> None:
        self._config = config
        self._session = session
        self._event_queue: queue.Queue[Dict[str, Any]] = queue.Queue()
        # Native task-event push: when the WebView enables it, task events are
        # delivered straight into window.N13Events.push() instead of waiting
        # for the frontend's poll_events cycle.  A single dispatcher thread
        # serialises evaluate_js calls and falls back to the queue on failure.
        self._event_push_enabled: bool = False
        self._event_push_queue: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()
        self._event_push_thread: Optional[threading.Thread] = None
        self._event_push_lock = threading.Lock()
        self._window = None
        self._live_server = None
        self._updater = UpdateController(config)
        self._updater.subscribe(self._on_update_state)
        self._session_downloaded: int = 0
        self._win_maximized: bool = False
        self._speed_history: List[float] = []
        self._bw_history: List[float] = []
        self._net_baseline: Optional[tuple[int, int]] = None
        self._net_baseline_time: float = 0.0
        self._shutdown_done: bool = False
        self._tray = None
        # Scheduler gate state, mirrored here so the auto-shutdown policy can
        # explain "waiting for the scheduler window" instead of guessing.
        self._scheduler_gate_on: bool = False
        # Normalized URL -> (probed_at, Analysis) — the task-scoped probe
        # hand-off source for add_download (never trusted blindly; the runner
        # re-validates URL match, freshness and SSRF before reuse).
        self._probe_cache: Dict[str, tuple] = {}

        # Pattern scan lifecycle. One active scan at a time; cancellation is
        # cooperative and polled between probes by the scanner.
        self._scan_lock = threading.Lock()
        self._scan_cancel = threading.Event()

        from core.paths import data_dir, migrate_legacy_saved_links

        # Migrate any legacy project-relative saved_links/ into the per-user
        # data directory (idempotent, originals preserved).
        project_root = Path(__file__).resolve().parent.parent
        migrate_legacy_saved_links(project_root)

        # Project layer first: it owns the shared SQLite connection and produces
        # the initial per-project gate snapshot, which TaskManager needs *before*
        # its constructor restores and starts downloads.  Reversing these two
        # would let a project the user had paused start work on the next launch.
        project_gates = self._create_projects(data_dir() / "downloads.db")

        runner = LegacyDownloadRunner(config, session, log=self._log)
        self._manager = TaskManager(
            runner,
            data_dir(),
            max_concurrent=getattr(config, "max_concurrent", 3),
            config=config,
            store=self._store,
            project_gates=project_gates,
        )
        self._manager.subscribe(self._on_task_event)
        log.info("[7] TaskManager ready (%d project gates)", len(project_gates))

        # Auto shutdown: its own state machine, policy and power abstraction.
        # The preference lives in the config; all runtime state lives in the
        # controller (never written back to the config).  Created before the
        # scheduler so the scheduler's first tick can already consult it.
        from core.auto_shutdown import AutoShutdownController

        self._auto_shutdown = AutoShutdownController(
            self._manager,
            config,
            power=auto_shutdown_power,
            logger=log,
            persist=lambda: save_config(self._config),
            scheduler=self._scheduler_snapshot,
            state_file=data_dir() / "auto_shutdown.json",
        )
        self._auto_shutdown.subscribe(self._on_auto_shutdown_state)

        # Scheduler: queue window gating + night speed override.
        from core.scheduler import Scheduler
        self._scheduler = Scheduler(
            config,
            on_gate=self._apply_scheduler_gate,
            on_speed=self._apply_scheduled_speed,
            on_tick=self._scheduler_tick,
            logger=log,
        )
        self._scheduler.start()

        # Per-task one-shot schedules. The database is authoritative; this
        # loop only fires rows that are actually due. Recovery runs once per
        # process so an old missed schedule is surfaced, never silently fired.
        from core.scheduled import ScheduledDownloadService, ScheduledRunner

        self._scheduled_service = ScheduledDownloadService(self._store.db)
        self._scheduled_runner = ScheduledRunner(
            self._scheduled_service,
            on_due=self._fire_scheduled_download,
            logger_obj=log,
        )
        self._missed_schedules = self._scheduled_service.recover_on_startup()
        # No polling thread for the common case of "no schedules". The loop is
        # started on demand when a row is created (or restored at startup).
        if self._scheduled_service.list_all():
            self._scheduled_runner.start()

        # Optional clipboard monitor (off by default).
        self._clipboard = None
        self._sync_clipboard_monitor()

        # Download rules (auto-configuration) stored under the user config dir.
        from core.rules import RuleEngine
        self._rules = RuleEngine(config_dir() / "rules.json")

        # Auto-start the loopback relay so browser integration is ready and a
        # second launch can forward URLs to this instance.  Best-effort: a
        # busy port simply means forwarding falls back to a friendly message.
        if getattr(config, "auto_start_server", True):
            try:
                self.start_live_server()
                log.info("[6] Live server ready on %s:%s", config.live_server_host, config.live_server_port)
            except Exception:
                pass

        log.info("[8] Application READY")
        # Recovery first (a previous run may have died mid-countdown), then the
        # cold-start handoff: process any URLs received via dldm:// while the
        # application was still initialising.  They go through the exact same
        # pipeline as a browser download (rules, categories, duplicate policy,
        # queue, autostart) -- nothing is bypassed and nothing is dropped.
        self._auto_shutdown.start()
        # A per-download shutdown request survives a restart on its task.  If
        # the work it was waiting for is still unfinished, re-arm the same
        # controller instead of losing the request (or powering off blindly).
        self._rearm_download_shutdown()
        self._drain_startup_urls()

    def _sync_clipboard_monitor(self) -> None:
        """Start/stop the clipboard monitor to match the config."""
        try:
            enabled = bool(getattr(self._config, "clipboard_monitor", False))
            if enabled and self._clipboard is None:
                from core.clipboard import ClipboardMonitor
                self._clipboard = ClipboardMonitor(
                    self._on_clipboard_url, logger=log
                )
                self._clipboard.start()
            elif not enabled and self._clipboard is not None:
                self._clipboard.stop()
                self._clipboard = None
        except Exception:
            self._clipboard = None

    def _on_clipboard_url(self, url: str) -> None:
        """A downloadable URL was copied while monitoring is on."""
        url = normalize_url(url)
        if not validate_url(url):
            return
        if getattr(self._config, "clipboard_autostart", False):
            try:
                allow, resolve = self._duplicate_policy_args(url, "", "")
                self.add_download(url, allow_duplicate=allow, resolve_conflict=resolve)
                self._event_queue.put_nowait({"type": "toast",
                                              "title": self._tray_labels().get("notification.download_started", "Download started"),
                                              "message": url[:80]})
            except Exception:
                pass
        else:
            self._event_queue.put_nowait({"type": "clipboard_url", "url": url})

    def _apply_scheduled_speed(self, bps: int) -> None:
        """Apply a scheduler-chosen bandwidth cap without mutating config.

        When the scheduler is off or outside the night window it reports the
        configured ``max_speed_bps``; in that case the override is *cleared* so
        future settings changes take effect, instead of the scheduler's value
        permanently pinning the limiter.
        """
        try:
            from core.throttle import set_schedule_override, sync_limiter_from_config
            configured = int(getattr(self._config, "max_speed_bps", 0) or 0)
            if int(bps or 0) == configured:
                set_schedule_override(None)
            else:
                set_schedule_override(bps)
            sync_limiter_from_config(self._config)
        except Exception:
            pass

    def _scheduler_tick(self) -> None:
        """Existing scheduler tick hook: project gates + per-download windows.

        Reusing this hook (rather than starting a second timer) means a window
        opening on the wall clock is noticed even when no download event occurs,
        and an end boundary can pause a running transfer promptly.
        """
        self.refresh_project_gates()
        try:
            self._manager.enforce_schedule_windows()
        except Exception:
            log.warning("Per-download schedule tick failed", exc_info=True)

    def _rearm_download_shutdown(self) -> None:
        """Restore a per-download shutdown request after a restart."""
        controller = getattr(self, "_auto_shutdown", None)
        if controller is None:
            return
        try:
            pending = self._manager.pending_shutdown_requests()
            if pending:
                controller.arm_for_download_completion(pending[0])
        except Exception:
            log.warning("Could not re-arm the download shutdown request", exc_info=True)

    def set_window(self, window) -> None:
        self._window = window
        try:
            window.events.maximized += self._on_win_maximized
            window.events.restored += self._on_win_restored
            window.events.minimized += self._on_win_minimized
            # The native WinForms handle only exists once the GUI loop starts;
            # once it is shown, apply the saved theme's window/taskbar icon.
            window.events.shown += self._on_window_shown
            # Fires before the window closes (title-bar X, Alt+F4, OS close).
            # Cleanup happens BEFORE the window is destroyed.
            window.events.closing += self._on_closing
        except Exception:
            pass
        self._start_tray()
        self._apply_theme_icon(self._prefs_theme())

    def _prefs_theme(self) -> str:
        prefs = self._load_ui_prefs()
        try:
            from core.app_icons import normalize_theme
            return normalize_theme(prefs.get("theme", "crimson"))
        except Exception:
            return "crimson"

    def _apply_theme_icon(self, theme: Optional[str] = None) -> None:
        """Apply the active theme to runtime-supported native icon surfaces."""
        try:
            from core.app_icons import apply_window_icon, normalize_theme
            ident = normalize_theme(theme if theme is not None else self._prefs_theme())
        except Exception:
            return
        if self._window is not None:
            try:
                apply_window_icon(self._window, ident)
            except Exception:
                pass
        tray = getattr(self, "_tray", None)
        if tray is not None:
            try:
                tray.set_theme(ident)
            except Exception:
                pass

    def _on_window_shown(self) -> None:
        self._apply_theme_icon(self._prefs_theme())

    def _on_win_minimized(self) -> None:
        if getattr(self._config, "minimize_to_tray", True) and self._window:
            try:
                self._window.hide()
            except Exception:
                pass
        self._event_queue.put_nowait({"type": "window", "minimized": True})

    def _start_tray(self) -> None:
        """Create the optional system tray (best-effort; off without pywin32)."""
        try:
            from core.tray import SystemTray
            self._tray = SystemTray(
                on_show=self._tray_show,
                on_pause_all=lambda: self._manager.pause_all(),
                on_resume_all=lambda: self._manager.resume_all(),
                on_open_folder=self._tray_open_folder,
                on_settings=lambda: self._event_queue.put_nowait(
                    {"type": "navigate", "page": "settings"}),
                on_exit=self.shutdown,
            )
            self._tray.start()
            self._tray.set_labels(self._tray_labels())
            self._tray.set_tooltip(self._tray_tooltip())
        except Exception:
            self._tray = None

    def _tray_labels(self) -> dict[str, str]:
        """Return tray menu labels in the current UI language."""
        lang = getattr(self._config, "language", "en-US")
        # Newer saves use region codes; the tray currently ships English and
        # Persian, so map those two and fall back to English for the rest.
        lang = {"en-US": "en", "fa-IR": "fa"}.get(lang, lang)
        labels: dict[str, dict[str, str]] = {
            "en": {
                "tray.show": "Show N13",
                "tray.pause_all": "Pause all",
                "tray.resume_all": "Resume all",
                "tray.open_folder": "Open downloads folder",
                "tray.settings": "Settings",
                "tray.exit": "Exit",
                "tray.active": "active",
                "notification.download_started": "Download started",
                "notification.download_complete": "Download complete",
                "notification.download_failed": "Download failed",
                "toast.download_added": "Download added",
            },
            "fa": {
                "tray.show": "نمایش N13",
                "tray.pause_all": "توقف همه",
                "tray.resume_all": "ادامهٔ همه",
                "tray.open_folder": "باز کردن پوشهٔ دانلودها",
                "tray.settings": "تنظیمات",
                "tray.exit": "خروج",
                "tray.active": "فعال",
                "notification.download_started": "دانلود شروع شد",
                "notification.download_complete": "دانلود کامل شد",
                "notification.download_failed": "دانلود ناموفق بود",
                "toast.download_added": "دانلود اضافه شد",
            },
        }
        return labels.get(lang, labels["en"])

    def _tray_show(self) -> None:
        w = self._window
        if w:
            try:
                w.show()
                w.restore()
                w.focus()
            except Exception:
                pass

    def _tray_open_folder(self) -> None:
        try:
            d = self._config.download_dir
            if d and os.path.isdir(d):
                subprocess.Popen(["explorer", d])
        except Exception:
            pass

    def _tray_tooltip(self) -> str:
        stats = self.get_stats()
        active = self._tray_labels().get("tray.active", "active")
        return "N13\n{} {} · {}/s".format(stats["running"], active, stats["total_speed_display"])

    def _tray_tick(self) -> None:
        if getattr(self, "_tray", None) is not None:
            try:
                self._tray.set_tooltip(self._tray_tooltip())
            except Exception:
                pass

    def _on_win_maximized(self) -> None:
        self._win_maximized = True
        self._event_queue.put_nowait({"type": "window", "maximized": True})

    def _on_win_restored(self) -> None:
        self._win_maximized = False
        self._event_queue.put_nowait({"type": "window", "maximized": False})

    def _log(self, msg: str, *args, **kwargs) -> None:
        self._event_queue.put_nowait({"type": "log", "message": str(msg)})

    def _on_task_event(self, event: str, snapshot: TaskSnapshot) -> None:
        if event == "finished" and snapshot.state == TaskState.COMPLETED:
            self._session_downloaded += max(snapshot.completed, snapshot.total, 0)
        payload = {
            "type": "task",
            "event": event,
            "task": snapshot.to_dict(),
        }
        if self._event_push_enabled and self._window is not None:
            self._push_task_event(payload)
        else:
            self._event_queue.put_nowait(payload)
        self._maybe_notify(event, snapshot)
        # A project's completion action is evaluated in this same pipeline, so it
        # sees every task outcome exactly once and cannot race a separate watcher.
        self.maybe_run_completion_action(event, snapshot)
        # Every event that can change eligibility feeds the auto-shutdown
        # state machine (progress is filtered out inside the controller).
        controller = getattr(self, "_auto_shutdown", None)
        if controller is not None:
            controller.notify(event, snapshot)
        self._tray_tick()

    def _on_update_state(self, state: Dict[str, Any]) -> None:
        """Forward updater state changes to the frontend event stream."""
        self._event_queue.put_nowait({"type": "update_state", "state": state})

    def _maybe_notify(self, event: str, snapshot: TaskSnapshot) -> None:
        """Event-driven desktop notifications (never per-progress updates)."""
        cfg = self._config
        if not getattr(cfg, "notifications_enabled", True):
            return
        tray = getattr(self, "_tray", None)
        if tray is None:
            return
        name = snapshot.name
        labels = self._tray_labels()
        try:
            if event == "started" and getattr(cfg, "notify_started", False):
                tray.notify(labels.get("notification.download_started", "Download started"), name)
            elif event == "finished":
                if snapshot.state == TaskState.COMPLETED and getattr(cfg, "notify_completed", True):
                    tray.notify(labels.get("notification.download_complete", "Download complete"), name)
                elif snapshot.state == TaskState.FAILED and getattr(cfg, "notify_failed", True):
                    tray.notify(labels.get("notification.download_failed", "Download failed"),
                                f"{name} — {snapshot.error or 'unknown error'}")
        except Exception:
            pass

    # ── Auto shutdown ───────────────────────────────────────────
    # All logic lives in ``core.auto_shutdown``; this class only forwards
    # queue/scheduler/config changes in and pushes runtime state out.

    def _apply_scheduler_gate(self, on: bool) -> None:
        """Scheduler gate → queue gate, and re-evaluate auto shutdown.

        A queued task blocked by the scheduler window is still unfinished work,
        so the policy must see the gate to report "waiting for the scheduler
        window" rather than a generic reason.
        """
        self._scheduler_gate_on = bool(on)
        try:
            self._manager.set_scheduler_gate(on)
        except Exception:
            pass
        self._push_queue_status()
        controller = getattr(self, "_auto_shutdown", None)
        if controller is not None:
            controller.notify("scheduler_changed")

    def _scheduler_snapshot(self):
        """Current scheduler facts for the auto-shutdown policy."""
        from core.auto_shutdown import SchedulerSnapshot

        return SchedulerSnapshot(
            enabled=bool(getattr(self._config, "scheduler_enabled", False)),
            gated=bool(getattr(self, "_scheduler_gate_on", False)),
        )

    def _on_auto_shutdown_state(self, payload: Dict[str, Any]) -> None:
        """Push the controller's runtime state to the frontend.

        The UI renders ``state``/``reason`` directly — it must never infer the
        runtime situation from the ``shutdown_when_done`` preference flag.
        """
        self._event_queue.put_nowait({"type": "auto_shutdown_state", "status": payload})
        # A request that has been handed to Windows is consumed: clearing the
        # task flags stops a restart from resurrecting the same one-shot
        # request.  Silent on purpose — the queue is already finished.
        if payload.get("state") == "Executed":
            try:
                self._manager.clear_shutdown_requests()
            except Exception:
                pass

    def get_auto_shutdown_status(self) -> Dict[str, Any]:
        """Runtime auto-shutdown state (state machine, reason, countdown)."""
        return self._auto_shutdown.status()

    def set_auto_shutdown(self, enabled: bool) -> Dict[str, Any]:
        """Arm/disarm auto shutdown; disarming cancels a pending countdown."""
        status = self._auto_shutdown.set_enabled(bool(enabled))
        if not enabled:
            # "Off" is the master switch: it also forgets the per-download
            # requests, so none of them can re-arm on the next event.
            try:
                self._manager.clear_shutdown_requests()
            except Exception:
                pass
        return status

    def cancel_auto_shutdown(self) -> Dict[str, Any]:
        """User-initiated cancellation of a pending shutdown.

        Cancels the Windows shutdown, disarms the preference (so it cannot
        immediately re-arm and loop) and reports the resulting state.
        """
        status = self._auto_shutdown.cancel()
        try:
            self._manager.clear_shutdown_requests()
        except Exception:
            pass
        return status

    # ── Event polling ─────────────────────────────────────────────

    def poll_events(self) -> List[Dict[str, Any]]:
        events = []
        while True:
            try:
                events.append(self._event_queue.get_nowait())
            except queue.Empty:
                break
        return events

    def set_event_push(self, enabled: bool = True) -> Dict[str, Any]:
        """Enable/disable direct task-event push to the WebView.

        When enabled, task events bypass poll_events and are dispatched
        immediately through ``window.N13Events.push(payload)``.  Non-task
        events continue to use the queue/poll path.
        """
        self._event_push_enabled = bool(enabled)
        if self._event_push_enabled:
            self._ensure_event_push_thread()
        return {"ok": True, "enabled": self._event_push_enabled}

    def _ensure_event_push_thread(self) -> None:
        with self._event_push_lock:
            t = self._event_push_thread
            if t is not None and t.is_alive():
                return
            t = threading.Thread(
                target=self._event_push_loop,
                name="n13-event-push",
                daemon=True,
            )
            self._event_push_thread = t
            t.start()

    def _push_task_event(self, payload: Dict[str, Any]) -> None:
        if not self._event_push_enabled or self._window is None:
            self._event_queue.put_nowait(payload)
            return
        try:
            self._event_push_queue.put_nowait(payload)
            self._ensure_event_push_thread()
        except Exception:
            self._event_queue.put_nowait(payload)

    def _event_push_loop(self) -> None:
        while True:
            try:
                payload = self._event_push_queue.get(timeout=0.5)
            except queue.Empty:
                if not self._event_push_enabled:
                    return
                continue
            if payload is None:
                return
            if not self._event_push_enabled:
                self._event_queue.put_nowait(payload)
                continue
            delivered = False
            try:
                window = self._window
                if window is not None and hasattr(window, "evaluate_js"):
                    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                    script = (
                        "(function(evt){try{"
                        "if(!window.N13Events||typeof window.N13Events.push!=='function')return false;"
                        "window.N13Events.push(evt);return true;"
                        "}catch(e){return false;}})(%s)" % encoded
                    )
                    delivered = window.evaluate_js(script) is True
            except Exception:
                delivered = False
            if not delivered:
                # Never lose an event if the WebView is unavailable/closing.
                self._event_queue.put_nowait(payload)

    def get_downloads(self) -> List[Dict[str, Any]]:
        return [s.to_dict() for s in self._manager.snapshots()]

    def get_history(self) -> List[Dict[str, Any]]:
        return self._manager.history[:200]

    def clear_history(self) -> None:
        self._manager.clear_history()

    def remove_history_entry(self, task_id: str) -> None:
        self._manager.remove_history(task_id)

    def get_download(self, task_id: str) -> Optional[Dict[str, Any]]:
        snap = self._manager.get(task_id)
        return snap.to_dict() if snap else None

    # ── Download actions ──────────────────────────────────────────

    def _category_for_hint(self, hint: str, content_type: str = "") -> str:
        """Auto-detect a category from filename/URL + MIME when enabled.

        When automatic detection is disabled the download is still classified
        into the catch-all "Other" category so the new category subfolder rule
        and navigation remain consistent.
        """
        from core.analyzer import detect_category
        if not getattr(self._config, "auto_categorize", True):
            return "Other"
        ext_map = getattr(self._config, "category_extensions", None) or {}
        return detect_category(hint, content_type, ext_map=ext_map)

    def _resolve_directory(self, directory: str, category: str, hint: str) -> str:
        """Pick the destination: explicit dir, else per-category override."""
        if directory:
            return directory
        base = self._config.download_dir
        cat = category or self._category_for_hint(hint)
        return self._config.resolve_category_dir(cat, base) or base

    def resolve_destination(self, base_dir: str = "", category: str = "") -> Dict[str, Any]:
        """The folder a download for *category* would be saved into.

        A single, backend-owned answer for every entry point.  The New Download
        dialog used to compute ``<download_dir>\\<Category>`` itself while a
        browser-extension delivery let the backend resolve it through
        ``category_dirs`` — so the same URL could be saved in two different
        places, and a stale ``category_dirs`` entry made only the
        extension-triggered copy fail.  Asking here keeps one rule for all
        callers, including the unavailable-override fallback.

        Pure: it only computes the path, it never creates anything.
        """
        base = (base_dir or "").strip() or self._config.download_dir
        cat = (category or "").strip() or "General"
        return {
            "directory": self._config.resolve_category_dir(cat, base) or base,
            "category": cat,
        }

    def check_duplicate(self, url: str, directory: str = "", filename: str = "") -> Dict[str, Any]:
        """Duplicate-detection check for a download about to be added."""
        return self._manager.check_duplicate(url or "", directory or "", filename or "")

    def _rule_overrides(self, url: str, filename: str, size: int = 0, content_type: str = "") -> Optional[Dict[str, Any]]:
        """Best matching download rule, or None (only when rules are enabled)."""
        if not getattr(self._config, "rules_enabled", True):
            return None
        rule = self._rules.evaluate(url or "", filename or "", int(size or 0), content_type or "")
        if rule is None:
            return None
        from core.analyzer import normalize_category
        return {
            "category": normalize_category(rule.category) if rule.category else "",
            "folder": rule.folder or "",
            "priority": rule.priority_value,
            "connection_mode": rule.connection_mode or "",
            "num_threads": rule.manual_connections if rule.connection_mode == "manual" else 0,
        }

    def _valid_project_id(self, project_id: str) -> str:
        """Never persist a deleted/unknown group id on a new task."""
        from core.db import DEFAULT_PROJECT_ID
        from projects.models import ProjectError

        pid = str(project_id or "").strip()
        if not pid:
            return DEFAULT_PROJECT_ID
        try:
            self._projects.get(pid)
            return pid
        except ProjectError:
            return DEFAULT_PROJECT_ID

    @staticmethod
    def _resolve_boost_mode(requested: Any, config: AppConfig) -> str:
        """Normalise the per-download Boost choice.

        Empty means "let the saved automatic setting decide"; explicit
        "boost"/"normal" comes from the one-time add prompt and is persisted on
        the task so retries/resumes never ask again.
        """
        mode = str(requested or "").strip().lower()
        if mode not in ("auto", "boost", "normal"):
            mode = ""
        if not mode:
            mode = "auto" if bool(getattr(config, "boost_auto", False)) else "normal"
        return mode

    def get_boost_availability(self, url: str = "") -> Dict[str, Any]:
        """Report whether Multi-Internet Boost is offered for a new download."""
        try:
            from core.multi_internet import boost_availability

            return boost_availability(self._config, url=url)
        except Exception as exc:
            log.debug("Boost availability check failed: %s", exc)
            return {
                "available": False,
                "auto": bool(getattr(self._config, "boost_auto", False)),
                "prompt": False,
                "allow_metered": bool(getattr(self._config, "boost_allow_metered", False)),
                "proxy": False,
                "vpn": False,
                "verified": False,
                "connections": [],
                "connection_count": 0,
                "metered_available": False,
                "metered_unknown": False,
                "reason": "error",
                "excluded": [],
            }

    def add_download(self, url: str, directory: str = "", label: str = "",
                     checksum: str = "", autostart: bool = True,
                     category: str = "", allow_duplicate: bool = False,
                     resolve_conflict: str = "", size: int = 0,
                     content_type: str = "", project_id: str = "",
                     schedule_start: str = "", schedule_end: str = "",
                     shutdown_when_done: bool = False,
                     boost_mode: str = "") -> str:
        from core.scheduler import normalize_task_schedule

        # Validate the window before any side effect (a "replace" policy would
        # otherwise delete the destination file for a request we then reject).
        # ``00:00`` normalises to "unset"; equal boundaries are refused because
        # they describe a window that can never open.
        try:
            schedule_start, schedule_end = normalize_task_schedule(
                schedule_start, schedule_end)
        except ValueError:
            self._log("Rejected a download with an invalid schedule")
            return ""
        shutdown_requested = bool(shutdown_when_done)
        project_id = self._valid_project_id(project_id)
        # Both "allow" and "rename" mean the user wants another task; rename
        # additionally gives it a unique destination name (below).
        if resolve_conflict == "rename":
            allow_duplicate = True
        hint = label or url
        rule = self._rule_overrides(url, hint, size, content_type)
        # A project's destination is a *default*, not an override: an explicit
        # directory, or one a download rule supplied, still wins.  "Add to
        # project" must never silently redirect a download the user pointed at a
        # specific folder.  The project folder is still the base for automatic
        # category subfolders, exactly like the global download folder.
        explicit_directory = directory
        project_base = ""
        if not explicit_directory and project_id:
            project_base = self.project_directory(project_id)
        if rule:
            # Rules fill in only what the user has NOT explicitly chosen.
            if not category and rule["category"]:
                category = rule["category"]
            if not explicit_directory and not project_base and rule["folder"]:
                explicit_directory = rule["folder"]
        cat = category or self._category_for_hint(hint, content_type)
        if explicit_directory:
            resolved = explicit_directory
        elif project_base:
            resolved = self._config.resolve_category_dir(cat, project_base) or project_base
        else:
            resolved = self._resolve_directory("", cat, hint)
        if resolve_conflict == "replace":
            self._delete_destination_file(resolved, label or "")
        final_label = label
        if resolve_conflict == "rename" and label:
            # "Rename" is a distinct product policy: the new task must be
            # created with a unique destination filename now, not merely be
            # allowed to collide and rely on the engine to pick a path later.
            from core.utils import unique_filepath

            final_label = Path(unique_filepath(Path(resolved), label)).name
        priority = int(rule["priority"]) if rule else 5
        conn = rule["connection_mode"] if rule else ""
        nthreads = int(rule["num_threads"]) if rule else 0
        # Task-scoped probe hand-off: reuse a fresh probe result for THIS url
        # so the queue's ANALYZING step does not probe it again.  The runner
        # still validates it (URL match, freshness, SSRF) before reuse.
        probe_analysis = None
        entry = self._probe_cache.get(self._probe_key(url))
        if entry is not None and (time.time() - entry[0]) <= _PROBE_CACHE_TTL:
            probe_analysis = entry[1]
        request = DownloadRequest(
            url=url, directory=resolved, checksum=checksum, label=final_label, category=cat,
            priority=priority, connection_mode=conn, num_threads=nthreads,
            probe_analysis=probe_analysis, project_id=project_id or "",
            schedule_start=schedule_start, schedule_end=schedule_end,
            shutdown_when_done=shutdown_requested,
            boost_mode=self._resolve_boost_mode(boost_mode, self._config),
        )
        task_id = self._manager.add(
            request, autostart=autostart, allow_duplicate=allow_duplicate)
        controller = getattr(self, "_auto_shutdown", None)
        if shutdown_requested and task_id and controller is not None:
            # Reuse the existing controller: it arms, but the ordinary policy
            # still waits for the *whole* queue to finish successfully.
            try:
                controller.arm_for_download_completion(task_id)
            except Exception:
                log.warning("Could not arm the download shutdown request", exc_info=True)
        return task_id

    @staticmethod
    def _delete_destination_file(directory: str, filename: str) -> None:
        """Delete an existing destination file (Replace policy).

        Only a bare filename is ever removed (never a path / traversal), and
        only if it is a regular file.
        """
        if not filename:
            return
        name = Path(filename).name
        if not name or name in (".", ".."):
            return
        try:
            p = Path(directory) / name
            if p.is_file():
                p.unlink()
        except OSError:
            pass

    def _duplicate_policy_args(self, url: str, directory: str, filename: str) -> tuple:
        """(allow_duplicate, resolve_conflict) for non-interactive add flows."""
        policy = getattr(self._config, "duplicate_policy", "ask")
        allow = policy == "allow"
        resolve = "replace" if policy == "replace" else "rename" if policy == "rename" else ""
        return allow, resolve

    def add_batch(self, urls: List[str], directory: str, project_id: str = "") -> int:
        """Legacy int-returning batch add. Kept for existing call sites."""
        return int(self.add_batch_report(urls, directory, project_id)["added"])

    def add_batch_report(
        self,
        urls: List[str],
        directory: str,
        project_id: str = "",
        autostart: bool = True,
    ) -> Dict[str, Any]:
        """Create a batch and report what actually happened, per outcome.

        The scan-review flow needs an honest breakdown: a URL that resolved to
        an existing task is a duplicate, not a new download. Nothing here
        starts anything unless ``autostart`` is True.
        """
        from ui.common import name_from_url

        project_id = self._valid_project_id(project_id)
        policy = getattr(self._config, "duplicate_policy", "ask")
        explicit_directory = directory
        project_base = ""
        if not explicit_directory and project_id:
            project_base = self.project_directory(project_id)
        # "rename" must also bypass the same-URL dedupe: the user explicitly
        # asked for another file, and we just gave it a unique name.
        allow_duplicate = policy in ("allow", "rename")
        requests: List[DownloadRequest] = []
        skipped = 0
        reserved: set = set()
        for u in urls or []:
            if not str(u).strip():
                skipped += 1
                continue
            rule = self._rule_overrides(u, name_from_url(u))
            cat = self._category_for_hint(u)
            if rule and rule["category"]:
                cat = rule["category"]
            if explicit_directory:
                resolved = explicit_directory
            elif project_base:
                resolved = self._config.resolve_category_dir(cat, project_base) or project_base
            else:
                resolved = self._resolve_directory("", cat, u)
                if rule and rule["folder"]:
                    resolved = rule["folder"]
            if policy == "replace":
                self._delete_destination_file(resolved, name_from_url(u))
            label = name_from_url(u)
            if policy == "rename" and label:
                from core.utils import unique_filepath

                candidate = Path(unique_filepath(Path(resolved), label)).name
                stem, suffix = Path(candidate).stem, Path(candidate).suffix
                counter = 1
                key = (resolved, candidate.lower())
                while key in reserved:
                    candidate = f"{stem} ({counter}){suffix}"
                    counter += 1
                    key = (resolved, candidate.lower())
                reserved.add(key)
                label = candidate
            requests.append(DownloadRequest(
                url=u, directory=resolved, category=cat, label=label,
                priority=int(rule["priority"]) if rule else 5,
                connection_mode=rule["connection_mode"] if rule else "",
                num_threads=int(rule["num_threads"]) if rule else 0,
                project_id=project_id or "",
                boost_mode=self._resolve_boost_mode("", self._config),
            ))
        if not requests:
            return {"added": 0, "duplicates": 0, "skipped": skipped,
                    "failed": 0, "ids": [], "total": 0}

        # add_many returns an EXISTING task's id when the duplicate policy
        # de-duplicates a request. Count only ids that did not exist before
        # this call, otherwise a repeated submission is falsely "added".
        existing_ids = {snap.id for snap in self._manager.snapshots()}
        ids = self._manager.add_many(
            requests, autostart=False, allow_duplicate=allow_duplicate)
        seen = set(existing_ids)
        added_ids = []
        duplicates = 0
        for task_id in ids:
            if task_id in seen:
                duplicates += 1
            else:
                seen.add(task_id)
                added_ids.append(task_id)
        if autostart:
            self._manager.start_all()
        return {
            "added": len(added_ids),
            "duplicates": duplicates,
            "skipped": skipped,
            "failed": 0,
            "ids": added_ids,
            "total": len(requests),
        }

    # ── Download rules CRUD ──────────────────────────────────────────

    def get_rules(self) -> List[Dict[str, Any]]:
        return self._rules.all()

    def add_rule(self, rule: Dict[str, Any]) -> str:
        from core.rules import DownloadRule
        r = DownloadRule.from_dict(rule)
        return self._rules.add(r)

    def update_rule(self, rule_id: str, fields: Dict[str, Any]) -> bool:
        return self._rules.update(rule_id, fields)

    def delete_rule(self, rule_id: str) -> bool:
        return self._rules.delete(rule_id)

    def duplicate_rule(self, rule_id: str) -> Optional[str]:
        return self._rules.duplicate(rule_id)

    def reorder_rules(self, rule_ids: List[str]) -> None:
        self._rules.reorder(rule_ids)

    def test_rule(self, url: str) -> Dict[str, Any]:
        """Rule preview: evaluate *url* and report the matched rule + actions."""
        from ui.common import name_from_url
        rule = self._rules.evaluate(url or "", name_from_url(url or ""))
        if rule is None:
            return {"matched": False, "rule": None}
        return {
            "matched": True,
            "rule": rule.to_dict(),
            "actions": {
                "category": rule.category or "",
                "folder": rule.folder or "",
                "priority": rule.priority_value,
                "connection_mode": rule.connection_mode or "",
                "num_threads": rule.manual_connections if rule.connection_mode == "manual" else 0,
            },
        }

    def pause_download(self, task_id: str) -> None:
        self._manager.pause_task(task_id)

    def resume_download(self, task_id: str) -> None:
        self._manager.resume_task(task_id)

    def cancel_download(self, task_id: str) -> None:
        self._manager.cancel_task(task_id)

    def retry_download(self, task_id: str) -> None:
        self._manager.retry_task(task_id)

    def remove_download(self, task_id: str) -> None:
        self._manager.remove_task(task_id)

    def clear_finished(self) -> None:
        self._manager.clear_finished()

    def clear_failed(self) -> int:
        return self._manager.clear_failed()

    def clear_completed(self) -> int:
        return self._manager.clear_completed()

    def retry_failed(self) -> int:
        return self._manager.retry_failed()

    def move_task(self, task_id: str, delta: int) -> None:
        self._manager.move_task(task_id, int(delta))

    def set_priority(self, task_id: str, priority: int) -> None:
        self._manager.set_priority(task_id, int(priority))

    def set_task_speed_limit(self, task_id: str, bps: int) -> None:
        """Cap one download's bandwidth (bytes/second, 0 = unlimited)."""
        self._manager.set_task_speed_limit(task_id, int(bps or 0))

    # ---- queue ordering (absolute) -------------------------------------
    # ``move_task`` above shifts by a relative delta; these place tasks at an
    # absolute position so drag-and-drop and "move to top/bottom" stay exact.

    def reorder_tasks(
        self, task_ids: List[str], position: Optional[int] = None
    ) -> None:
        """Move *task_ids* as a block to *position* (or their current spot)."""
        self._manager.reorder_tasks(list(task_ids or []), position)

    def move_task_to(self, task_id: str, position: int) -> None:
        """Place one task at a 0-based absolute *position* in the queue."""
        self._manager.move_task_to(task_id, int(position))

    def move_to_top(self, task_id: str) -> None:
        self._manager.move_to_top(task_id)

    def move_to_bottom(self, task_id: str) -> None:
        self._manager.move_to_bottom(task_id)

    def queue_plan(self) -> List[Dict[str, Any]]:
        """Effective start order + estimated start time for waiting tasks.

        Values are ``None`` where they genuinely cannot be measured; the UI
        must render those as "unknown" rather than inventing a number.
        """
        return self._manager.queue_plan()

    def rename_download(self, task_id: str, new_name: str) -> Dict[str, Any]:
        """Rename a download's target file (and the file on disk if finished)."""
        try:
            return self._manager.rename_task(task_id, new_name)
        except Exception as exc:  # never let a rename crash the UI
            log.exception("rename failed")
            return {"ok": False, "error": str(exc), "name": "", "path": ""}

    def pause_all(self) -> Dict[str, Any]:
        """Pause everything: close the queue gate and stop every active task."""
        self._manager.pause_all()
        return self._publish_queue_status()

    def resume_all(self) -> Dict[str, Any]:
        """Resume everything: open the queue gate and resume every pause."""
        self._manager.resume_all()
        return self._publish_queue_status()

    # ---- queue gate -----------------------------------------------------
    # The gate is a *runtime* state, separate from any task's PAUSED status:
    # it stops new downloads starting without touching the ones in flight.
    # The UI renders this rather than inferring it from the last button
    # pressed.  See docs/QUEUE.md §1.

    def pause_queue(self) -> Dict[str, Any]:
        """Stop starting new downloads; leave running ones alone."""
        self._manager.pause_queue()
        return self._publish_queue_status()

    def resume_queue(self) -> Dict[str, Any]:
        """Allow new downloads to start again."""
        self._manager.resume_queue()
        return self._publish_queue_status()

    def get_queue_status(self) -> Dict[str, Any]:
        """Runtime queue state, so the UI never has to guess at it."""
        return {
            "paused": self._manager.queue_paused,
            "scheduler_gate": self._scheduler_gate_on,
            "max_concurrent": self._manager.max_concurrent,
        }

    def _push_queue_status(self) -> None:
        """Push the queue gate to the frontend without blocking on a reply.

        Runtime state is *pushed*, not polled: a paused queue that only became
        visible on the next slow tick would read as a stalled application.
        """
        try:
            self._event_queue.put_nowait(
                {"type": "queue_gate", "status": self.get_queue_status()}
            )
        except Exception:
            pass

    def _publish_queue_status(self) -> Dict[str, Any]:
        """Push the current gate state and also return it to the caller."""
        status = self.get_queue_status()
        self._push_queue_status()
        return status

    def start_task(self, task_id: str) -> Dict[str, Any]:
        """Start one waiting task now.

        This opens the queue gate as a documented side effect (see
        ``TaskManager.start_task``), so the new gate state is pushed rather
        than left for the UI to discover later.
        """
        self._manager.start_task(task_id)
        return self._publish_queue_status()

    @staticmethod
    def _task_file_path(snap) -> str:
        """Return the task's authoritative file path, or "" when unknown.

        ``resolved_path`` is recorded by the engine after unique-name handling
        and follows completed-task renames.  Fall back to the request metadata
        only for older records that predate that persisted path.
        """
        resolved = str(getattr(snap, "resolved_path", "") or "").strip()
        if resolved:
            return resolved
        directory = str(getattr(snap.request, "directory", "") or "").strip()
        name = str(
            getattr(snap, "filename", "")
            or getattr(snap.request, "name", "")
            or ""
        ).strip()
        if directory and name:
            return os.path.join(directory, name)
        return ""

    def open_folder(self, task_id: str) -> None:
        """Reveal this download's actual final file in its containing folder.

        The task's recorded destination is authoritative: never substitute the
        configured default download directory.  A missing file still opens its
        recorded parent directory when that directory exists; an inaccessible
        or unknown path is a silent no-op rather than an exception.
        """
        snap = self._manager.get(task_id)
        if not snap:
            return
        raw_path = self._task_file_path(snap)
        if not raw_path:
            return
        try:
            path = os.path.abspath(raw_path)
            directory = os.path.dirname(path)
            if not directory or not os.path.isdir(directory):
                return
            if os.path.isfile(path):
                # Windows Explorer's /select switch uses the destination path
                # as a single argument so spaces and non-ASCII names survive;
                # subprocess quotes the argument when needed.
                subprocess.Popen(["explorer", f"/select,{path}"])
            else:
                subprocess.Popen(["explorer", directory])
        except OSError:
            pass

    def open_file(self, task_id: str) -> bool:
        """Open the downloaded file with its default application."""
        snap = self._manager.get(task_id)
        if not snap:
            return False
        name = snap.filename or snap.name
        path = os.path.join(snap.request.directory, name)
        try:
            if os.path.isfile(path):
                os.startfile(path)  # type: ignore[attr-defined]
                return True
            return False
        except OSError:
            return False

    def redownload(self, task_id: str) -> None:
        """Re-queue a task (works for failed/cancelled/completed)."""
        self._manager.retry_task(task_id)

    def open_path(self, path: str) -> bool:
        """Open an arbitrary directory in Explorer (history page)."""
        try:
            if path and os.path.isdir(path):
                subprocess.Popen(["explorer", path])
                return True
        except Exception:
            pass
        return False

    def open_file_from_history(self, entry: Dict[str, Any]) -> bool:
        """Open a history entry's file with its default application."""
        try:
            name = (entry or {}).get("name") or ""
            directory = (entry or {}).get("directory") or ""
            path = os.path.join(directory, name)
            if os.path.isfile(path):
                os.startfile(path)  # type: ignore[attr-defined]
                return True
        except OSError:
            pass
        return False

    def open_file_at(self, path: str) -> bool:
        """Open a file by its absolute path (duplicate-conflict 'Open')."""
        try:
            if path and os.path.isfile(path):
                os.startfile(path)  # type: ignore[attr-defined]
                return True
        except OSError:
            pass
        return False

    # ── Pattern Scan ─────────────────────────────────────────────

    def scan_pattern(self, pattern: str, directory: str = "", start: int = 1, padding: int = 2) -> Dict[str, Any]:
        """Legacy compact scan result (URLs only). Discovery never creates tasks."""
        report = self.scan_pattern_preview(pattern, start=start, padding=padding)
        return {"urls": report.get("urls", []), "count": len(report.get("urls", []))}

    def scan_pattern_preview(
        self, pattern: str, start: int = 1, padding: int = 2
    ) -> Dict[str, Any]:
        """Discover files for review. No tasks, no queue changes, no downloads."""
        from batch.pattern import scan_pattern_detailed

        with self._scan_lock:
            self._scan_cancel.clear()
            cancel = self._scan_cancel.is_set
            try:
                outcome = scan_pattern_detailed(
                    pattern, self._config, self._session,
                    start_num=start, padding=padding, cancel=cancel,
                )
                return outcome.to_dict()
            except Exception as e:
                return {
                    "items": [], "urls": [], "scanned": 0,
                    "stop_reason": "failed", "cancelled": False,
                    "discovered": 0, "available": 0, "unavailable": 0,
                    "not_found": 0, "failed_probes": 0, "error": str(e),
                }
            finally:
                self._scan_cancel.clear()

    def cancel_scan(self) -> bool:
        """Ask the running scan to stop at the next candidate."""
        if not self._scan_lock.locked():
            return False
        self._scan_cancel.set()
        return True

    # ── Per-task scheduling ────────────────────────────────────────

    def schedule_downloads(
        self,
        urls: List[str],
        directory: str,
        project_id: str = "",
        local_time: str = "",
        tz_name: str = "",
        autostart: bool = True,
    ) -> Dict[str, Any]:
        """Persist one one-shot schedule per URL, due at a local wall time."""
        from core.scheduled import resolve_due_at
        from ui.common import name_from_url
        import uuid

        clean = [str(u).strip() for u in (urls or []) if str(u or "").strip()]
        if not clean:
            return {"ok": False, "error": "no_urls", "scheduled": 0}
        try:
            due_at, zone = resolve_due_at(local_time, tz_name)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "scheduled": 0}
        batch_id = "batch_" + uuid.uuid4().hex[:10]
        project_id = self._valid_project_id(project_id)
        policy = getattr(self._config, "duplicate_policy", "ask")
        count = 0
        for url in clean:
            payload = {
                "url": url,
                "directory": directory or "",
                "project_id": project_id or "",
                "label": name_from_url(url),
                "checksum": "",
                "autostart": bool(autostart),
                "category": "",
                "allow_duplicate": policy == "allow",
            }
            try:
                self._scheduled_service.schedule(payload, due_at, zone, batch_id)
                count += 1
            except Exception as exc:
                self._log.warning("Could not schedule %s: %s", url, exc)
        if count:
            self._scheduled_runner.start()
        self._event_queue.put_nowait({"type": "scheduled_changed"})
        return {
            "ok": True, "scheduled": count, "batch_id": batch_id,
            "due_at": due_at, "tz_name": zone, "local_time": local_time,
        }

    def list_scheduled(self, status: str = "") -> List[Dict[str, Any]]:
        return self._scheduled_service.list_all(status)

    def get_missed_schedules(self) -> List[Dict[str, Any]]:
        """Schedules that expired while the app was closed — never auto-started."""
        return list(self._missed_schedules)

    def cancel_scheduled(self, sid: str) -> bool:
        ok = self._scheduled_service.cancel(sid)
        if ok:
            self._event_queue.put_nowait({"type": "scheduled_changed"})
        return ok

    def reschedule_scheduled(self, sid: str, local_time: str, tz_name: str = "") -> Dict[str, Any]:
        from core.scheduled import format_local, resolve_due_at

        try:
            due_at, zone = resolve_due_at(local_time, tz_name)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        ok = self._scheduled_service.reschedule(sid, due_at, zone)
        if ok:
            self._event_queue.put_nowait({"type": "scheduled_changed"})
        return {"ok": ok, "due_at": due_at, "local_time": format_local(due_at, zone)}

    def pause_scheduled(self, sid: str) -> bool:
        return self._scheduled_service.pause(sid)

    def resume_scheduled(self, sid: str) -> bool:
        return self._scheduled_service.resume(sid)

    def start_scheduled_now(self, sid: str) -> str:
        """Explicitly run a schedule now. Cancels the stored schedule first."""
        row = self._scheduled_service.get(sid)
        if not row:
            return ""
        payload = dict(row.get("payload") or {})
        self._scheduled_service.cancel(sid)
        task_id = self._create_scheduled_task(payload)
        if task_id:
            self._manager.start_task(task_id)
        return task_id

    def _create_scheduled_task(self, payload: Dict[str, Any]) -> str:
        return self.add_download(
            str(payload.get("url", "")),
            str(payload.get("directory", "")),
            str(payload.get("label", "")),
            str(payload.get("checksum", "")),
            bool(payload.get("autostart", True)),
            str(payload.get("category", "")),
            bool(payload.get("allow_duplicate", False)),
        )

    def _fire_scheduled_download(self, item: Dict[str, Any]) -> str:
        return self._create_scheduled_task(dict(item.get("payload") or {}))

    # ── Delete File ──────────────────────────────────────────────

    def delete_file(self, task_id: str) -> bool:
        snap = self._manager.get(task_id)
        if not snap:
            return False
        name = snap.filename or snap.name
        if not name:
            return False
        file_path = os.path.join(snap.request.directory, name)
        try:
            if os.path.isfile(file_path):
                os.remove(file_path)
                return True
            return False
        except OSError:
            return False

    # ── URL validation ────────────────────────────────────────────

    @staticmethod
    def _probe_key(url: str) -> str:
        """Cache key for a probe result: the resource identity of *url*.

        Keyed by :func:`core.urls.canonical_url` (not the raw string) so the
        same link pasted with different host casing, a redundant default port,
        or a trailing ``#fragment`` reuses the probe instead of re-probing —
        the fragment is never sent to the server, so it cannot change what the
        probe would find.
        """
        return canonical_url(normalize_url(url or ""))

    def parse_batch_urls(self, text: str) -> Dict[str, Any]:
        """Parse a pasted multi-URL block without downloading anything.

        Uses the same extractor the CLI uses, so the Batch page accepts URLs in
        prose, behind quotes, and without a scheme just as the rest of the app
        does.  Returns the canonicalised, deduplicated URLs plus counts for
        duplicates and lines that contained no URL, so the UI can say exactly
        what it accepted instead of reporting a single opaque number.
        """
        from core.urls import extract_urls

        lines = [line.strip() for line in str(text or "").splitlines()]
        filled = [line for line in lines if line]
        urls = extract_urls("\n".join(filled), allow_bare_domains=True)
        raw_total = sum(len(extract_urls(line, allow_bare_domains=True)) for line in filled)
        skipped = sum(1 for line in filled if not extract_urls(line, allow_bare_domains=True))
        return {
            "urls": urls,
            "accepted": len(urls),
            "duplicates": max(0, raw_total - len(urls)),
            "skipped": skipped,
        }

    def validate_url(self, url: str) -> Dict[str, Any]:
        url = normalize_url(url)
        valid = validate_url(url)
        return {"valid": valid, "normalized": url if valid else ""}

    def probe_url(self, url: str) -> Dict[str, Any]:
        """Lightweight HEAD/range probe used by the New Download dialog to
        auto-detect filename and size before the download starts.

        The full analysis result is cached per URL (short TTL) and handed to
        the queue when the user adds the download, so the same URL is not
        probed a second time by the ANALYZING step.
        """
        from core.analyzer import analyze_url as _analyze
        url = normalize_url(url or "")
        if not validate_url(url):
            return {"ok": False, "error": "Enter a valid http(s) URL", "normalized": ""}
        try:
            a = _analyze(url, self._config, self._session)
            if a.ok:
                self._probe_cache[self._probe_key(url)] = (time.time(), a)
        except Exception as exc:  # never leak a traceback into the UI
            return {"ok": False, "error": str(exc), "normalized": url}
        return {
            "ok": a.ok,
            "size": int(a.total_size or 0),
            "size_display": human_size(a.total_size) if a.total_size else "",
            "range": bool(a.supports_range),
            "filename": a.filename or "",
            "content_type": a.content_type or "",
            "category": self._category_for_hint(a.filename or "", a.content_type or "") if a.ok else "",
            "error": a.error or "",
            "normalized": url,
        }

    def analyze_url(self, url: str) -> Dict[str, Any]:
        """Full pre-download analysis (filename, size, server, media detection)."""
        from core.analyzer import analyze_url as _analyze
        url = normalize_url(url or "")
        if not validate_url(url):
            return {"ok": False, "error": "Enter a valid http(s) URL"}
        try:
            a = _analyze(url, self._config, self._session)
            if a.ok:
                self._probe_cache[self._probe_key(url)] = (time.time(), a)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        result = a.to_dict()
        result["normalized"] = url
        result["size_display"] = human_size(a.total_size) if a.total_size else ""
        result["category"] = (
            self._category_for_hint(a.filename or "", a.content_type or "") if a.ok else ""
        )
        return result

    # ── Settings ──────────────────────────────────────────────────

    def get_settings(self) -> Dict[str, Any]:
        d = asdict(self._config)
        result = {}
        for k, v in d.items():
            if isinstance(v, (str, int, float, bool)) or v is None:
                result[k] = v
            elif isinstance(v, (list, tuple, dict)):
                result[k] = v
            else:
                result[k] = str(v)
        return result

    def update_settings(self, settings: Dict[str, Any]) -> bool:
        for k, v in settings.items():
            if hasattr(self._config, k):
                current = getattr(self._config, k)
                if isinstance(current, bool):
                    setattr(self._config, k, bool(v))
                elif isinstance(current, int):
                    setattr(self._config, k, int(v))
                elif isinstance(current, float):
                    setattr(self._config, k, float(v))
                elif isinstance(current, (dict, list)):
                    setattr(self._config, k, v)
                else:
                    setattr(self._config, k, v)
        save_config(self._config)
        try:
            self._session.configure(self._config)
        except Exception:
            pass
        from core.throttle import sync_limiter_from_config
        sync_limiter_from_config(self._config)
        self._sync_clipboard_monitor()
        if "max_concurrent" in settings:
            try:
                self._manager.set_max_concurrent(int(self._config.max_concurrent))
            except Exception:
                pass
        if "language" in settings and self._tray is not None:
            try:
                self._tray.set_labels(self._tray_labels())
            except Exception:
                pass
        # Keep the auto-shutdown state machine in step with the new settings:
        # the preference itself, plus the policy knobs and the scheduler.
        controller = getattr(self, "_auto_shutdown", None)
        if controller is not None:
            if "shutdown_when_done" in settings:
                controller.set_enabled(
                    bool(getattr(self._config, "shutdown_when_done", False))
                )
                if not bool(getattr(self._config, "shutdown_when_done", False)):
                    try:
                        self._manager.clear_shutdown_requests()
                    except Exception:
                        pass
            else:
                controller.notify("config_changed")
        return True

    def select_directory(self) -> str:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        path = filedialog.askdirectory(initialdir=self._config.download_dir)
        root.destroy()
        return path or ""

    def select_file(self) -> str:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        path = filedialog.askopenfilename()
        root.destroy()
        return path or ""

    def read_text_file(self, path: str) -> Dict[str, Any]:
        """Read a small text file (used to import batch URL lists)."""
        try:
            p = Path(path or "")
            if not p.is_file():
                return {"ok": False, "text": "", "error": "File not found"}
            if p.stat().st_size > 2_000_000:
                return {"ok": False, "text": "", "error": "File is too large (max 2 MB)"}
            return {"ok": True, "text": p.read_text(encoding="utf-8", errors="ignore")}
        except OSError as exc:
            return {"ok": False, "text": "", "error": str(exc)}

    # ── Window controls (frameless window) ──────────────────────────

    def window_minimize(self) -> None:
        if self._window:
            try:
                self._window.minimize()
            except Exception:
                pass

    def window_toggle_maximize(self) -> None:
        if not self._window:
            return
        try:
            if self._win_maximized:
                self._window.restore()
            else:
                self._window.maximize()
        except Exception:
            pass

    def window_close(self) -> None:
        """Frameless X button."""
        if getattr(self._config, "close_to_tray", False):
            if self._window:
                try:
                    self._window.hide()
                except Exception:
                    pass
            return
        # Normal close: run the full safe shutdown, then destroy.
        self.shutdown()

    def window_set_bounds(self, x: int, y: int, width: int, height: int) -> None:
        """Move + resize from the JS frameless border-drag handler."""
        if not self._window:
            return
        try:
            width = max(1120, int(width))
            height = max(680, int(height))
            self._window.move(int(x), int(y))
            self._window.resize(width, height)
        except Exception:
            pass

    def log_js(self, message: str) -> None:
        """Frontend error reporting — surfaces JS exceptions in stderr."""
        log.warning("JS: %s", message)

    # ── Theme ─────────────────────────────────────────────────────

    def _load_ui_prefs(self) -> Dict[str, Any]:
        prefs_path = config_dir() / "ui_prefs.json"
        try:
            return json.loads(prefs_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_ui_prefs(self, prefs: Dict[str, Any]) -> None:
        prefs_path = config_dir() / "ui_prefs.json"
        prefs_path.parent.mkdir(parents=True, exist_ok=True)
        prefs_path.write_text(json.dumps(prefs, indent=2), encoding="utf-8")

    def get_theme_config(self) -> Dict[str, Any]:
        prefs = self._load_ui_prefs()
        return {
            "theme": prefs.get("theme", "dark"),
            "accent": prefs.get("accent", "#EF4444"),
        }

    def save_theme_config(self, prefs: Dict[str, Any]) -> None:
        existing = self._load_ui_prefs()
        existing.update({k: prefs[k] for k in ("theme", "accent") if k in prefs})
        self._save_ui_prefs(existing)
        if "theme" in prefs:
            self._apply_theme_icon(existing.get("theme"))

    # ── Updates ───────────────────────────────────────────────────

    def get_version(self) -> str:
        from core.version import get_version
        return get_version()

    def get_update_settings(self) -> Dict[str, Any]:
        prefs = self._load_ui_prefs()
        return {
            "current_version": self.get_version(),
            "auto_update_check": bool(getattr(self._config, "auto_update_check", True)),
            "skipped_version": prefs.get("skipped_update_version", ""),
            "last_checked": prefs.get("update_last_checked", ""),
        }

    def set_auto_update_check(self, enabled: bool) -> bool:
        self._config.auto_update_check = bool(enabled)
        save_config(self._config)
        return True

    def check_for_updates(self, manual: bool = False) -> Dict[str, Any]:
        """Trigger a background update check.

        Both manual and automatic checks record the last-checked timestamp;
        automatic checks are the startup-once background flow and never show
        dialogs on their own.
        """
        prefs = self._load_ui_prefs()
        prefs["update_last_checked"] = datetime.now().isoformat()
        self._save_ui_prefs(prefs)
        self._updater.check()
        return self._updater.get_state()

    def get_update_state(self) -> Dict[str, Any]:
        return self._updater.get_state()

    def download_update(self) -> Dict[str, Any]:
        self._updater.download()
        return self._updater.get_state()

    def cancel_update_download(self) -> Dict[str, Any]:
        """Cancel the in-progress installer download (state reset follows)."""
        self._updater.cancel_download()
        return self._updater.get_state()

    def install_update(self, restart: bool = True) -> Dict[str, Any]:
        """Hand the verified installer to the independent PowerShell updater.

        Sequence: the updater script (update.ps1, staged in %TEMP%) is
        launched detached via powershell.exe and must verify the installer
        checksum and confirm it is alive BEFORE N13 shuts down; only then does
        the normal safe-shutdown path run and the process exit.  The PowerShell
        updater waits for N13 to terminate, runs the verified EXE installer
        (@DIR) or MSI package through Windows Installer (INSTALLFOLDER=) into
        the SAME directory without removing %LOCALAPPDATA%\\N13, verifies the
        new N13.exe version, relaunches it and cleans up.  N13 itself never
        runs the installer.
        """
        import threading

        state = self._updater.get_state()
        if state.get("state") != "ready_to_install":
            log.warning("UPDATE: install requested but updater state is %s", state.get("state"))
            return {"status": "not_ready", "state": state}

        def _install_then_exit() -> None:
            try:
                # Give the JS response a moment to return before tearing down.
                import time
                time.sleep(0.4)
                log.info("UPDATE: launching PowerShell updater and preparing shutdown")
                ok, err = self._updater.install()
                if not ok:
                    log.error("UPDATE: updater launch failed (%s)", err)
                    return
                log.info("UPDATE: updater acknowledged; shutting down N13")
                self.shutdown()
            except Exception as exc:
                log.error("UPDATE: install thread failed: %s", exc)

        threading.Thread(target=_install_then_exit, daemon=False).start()
        return {"status": "installing"}

    def skip_update_version(self, version: str) -> bool:
        prefs = self._load_ui_prefs()
        prefs["skipped_update_version"] = version
        self._save_ui_prefs(prefs)
        return True

    def clear_skipped_update(self) -> bool:
        prefs = self._load_ui_prefs()
        prefs.pop("skipped_update_version", None)
        self._save_ui_prefs(prefs)
        return True

    # ── Dashboard stats ───────────────────────────────────────────

    def get_stats(self) -> Dict[str, Any]:
        snaps = self._manager.snapshots()
        total_speed = sum(s.speed_bps for s in snaps if s.state == TaskState.DOWNLOADING)
        return {
            "running": sum(1 for s in snaps if s.state == TaskState.DOWNLOADING),
            "queued": sum(1 for s in snaps if s.state == TaskState.QUEUED),
            "paused": sum(1 for s in snaps if s.state == TaskState.PAUSED),
            "completed": sum(1 for s in snaps if s.state == TaskState.COMPLETED),
            "failed": sum(1 for s in snaps if s.state == TaskState.FAILED),
            "total_speed_bps": total_speed,
            "total_speed_display": human_size(total_speed) + "/s",
        }

    def get_analytics(self) -> Dict[str, Any]:
        """Local-only download analytics computed from history + live tasks."""
        from datetime import datetime
        from pathlib import Path

        hist = self._manager.history
        completed = [h for h in hist if h.get("status") == "Complete"]
        failed = [h for h in hist if h.get("status") == "Failed"]
        cancelled = [h for h in hist if h.get("status") == "Cancelled"]
        total_bytes = sum(int(h.get("size_bytes") or 0) for h in hist)
        speeds = [float(h.get("avg_speed") or 0) for h in completed if h.get("avg_speed")]
        durations = [float(h.get("duration") or 0) for h in completed]
        by_day: Dict[str, int] = {}
        by_category: Dict[str, int] = {}
        by_type: Dict[str, int] = {}
        by_mode: Dict[str, int] = {
            "auto": 0, "balanced": 0, "high_performance": 0,
            "conservative": 0, "manual": 0, "inherit": 0,
        }

        for h in hist:
            cat = h.get("category") or "General"
            by_category[cat] = by_category.get(cat, 0) + 1
            ext = Path(h.get("name") or "").suffix.lstrip(".").lower() or "none"
            by_type[ext] = by_type.get(ext, 0) + 1
            mode = _mode_bucket(h.get("connection_mode"))
            by_mode[mode] += 1
            try:
                day = datetime.strptime(str(h.get("finished", ""))[:10], "%Y-%m-%d")
                key = day.strftime("%Y-%m-%d")
                by_day[key] = by_day.get(key, 0) + 1
            except (ValueError, TypeError):
                pass

        # Live tasks also count toward mode usage.
        for s in self._manager.snapshots():
            by_mode[_mode_bucket(s.connection_mode)] += 1

        top_categories = sorted(by_category.items(), key=lambda kv: -kv[1])[:8]
        top_types = sorted(by_type.items(), key=lambda kv: -kv[1])[:10]

        return {
            "total_downloads": len(hist),
            "completed": len(completed),
            "failed": len(failed),
            "cancelled": len(cancelled),
            "total_bytes": total_bytes,
            "total_bytes_display": human_size(total_bytes),
            "avg_speed": (sum(speeds) / len(speeds)) if speeds else 0.0,
            "peak_speed": max(speeds) if speeds else 0.0,
            "avg_duration": (sum(durations) / len(durations)) if durations else 0.0,
            "total_duration": sum(durations),
            "downloads_per_day": dict(sorted(by_day.items())),
            "by_category": dict(top_categories),
            "by_type": dict(top_types),
            "by_mode": by_mode,
        }

    def get_system_stats(self) -> Dict[str, Any]:
        cpu = ram = 0.0
        disk_free = disk_total = disk_used = 0
        disk_percent = 0.0
        disk_path = _disk_usage_anchor(self._config.download_dir)
        try:
            import psutil
            cpu = psutil.cpu_percent(interval=None)
            ram = psutil.virtual_memory().percent
            if disk_path:
                du = psutil.disk_usage(disk_path)
                disk_free, disk_total, disk_used = du.free, du.total, du.used
                disk_percent = round((disk_used / disk_total) * 100, 1) if disk_total else 0.0
        except ImportError:
            pass
        except OSError:
            # The volume went away between the anchor check and the query (an
            # unplugged USB disk, a dropped network share).  Report "unknown"
            # rather than failing the whole call.
            disk_free = disk_total = disk_used = 0
            disk_percent = 0.0
        return {
            "cpu_percent": round(cpu, 1),
            "ram_percent": round(ram, 1),
            "disk_free": disk_free,
            "disk_free_display": human_size(disk_free),
            "disk_total": disk_total,
            "disk_total_display": human_size(disk_total),
            "disk_used": disk_used,
            "disk_used_display": human_size(disk_used),
            "disk_percent": disk_percent,
            "disk_known": bool(disk_total),
            "session_downloaded": self._session_downloaded,
            "session_downloaded_display": human_size(self._session_downloaded),
        }

    # ── Browser integration ───────────────────────────────────────

    def start_live_server(self) -> bool:
        from browser.live_server import LiveServer
        server = LiveServer(
            self._config, self._session,
            download_callback=self._browser_callback,
        )
        if server.start():
            self._live_server = server
            # Keep the installable extension's token.json in sync with the real
            # token the server now validates (reliable auth recovery).
            try:
                from browser.protocol import sync_extension_token
                sync_extension_token(self._config)
            except Exception:
                pass
            # Keep the native-messaging host registered so the extension can
            # launch the app silently (no Chrome protocol dialog). Idempotent.
            try:
                from browser.protocol import register_native_host
                register_native_host()
            except Exception:
                pass
            return True
        return False

    def stop_live_server(self) -> None:
        if self._live_server:
            try:
                self._live_server.stop()
            except Exception:
                pass
            self._live_server = None

    def live_server_status(self) -> Dict[str, Any]:
        return {
            "running": self._live_server is not None,
            "host": self._config.live_server_host,
            "port": self._config.live_server_port,
            "token": self._config.live_server_token[:12] + "...",
        }

    def scheduler_status(self) -> Dict[str, Any]:
        """Scheduler state (enabled, current gate, active speed cap)."""
        try:
            from core.throttle import get_global_limiter
            limiter = get_global_limiter()
            speed = limiter.max_rate if limiter else 0
        except Exception:
            speed = 0
        return {
            "enabled": bool(getattr(self._config, "scheduler_enabled", False)),
            "start_time": self._config.schedule_start_time,
            "stop_time": self._config.schedule_stop_time,
            "night_cap_bps": int(getattr(self._config, "night_speed_limit_bps", 0) or 0),
            "night_start": self._config.night_start_time,
            "night_end": self._config.night_end_time,
            "current_speed_bps": speed,
        }

    def read_clipboard_url(self) -> str:
        """Return the first download URL currently on the clipboard ("" if none).

        Native fallback for the UI's "Paste URL" action: a browser WebView may
        deny ``navigator.clipboard`` access, so the shell reads the clipboard
        itself.  Bounded and exception-safe — a hung clipboard owner yields ""
        rather than stalling the UI.
        """
        try:
            from core.clipboard import extract_url, read_clipboard_text

            return extract_url(read_clipboard_text()) or ""
        except Exception:
            return ""

    def clipboard_status(self) -> Dict[str, Any]:
        return {
            "monitoring": bool(getattr(self._config, "clipboard_monitor", False)),
            "autostart": bool(getattr(self._config, "clipboard_autostart", False)),
        }

    def create_extension(self) -> str:
        from browser.protocol import create_chrome_extension
        ext_dir = create_chrome_extension()
        token_path = ext_dir / "token.json"
        data = json.dumps({
            "live_server_url": f"http://127.0.0.1:{self._config.live_server_port}/download",
            "token": self._config.live_server_token,
        })
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(data, encoding="utf-8")
        return str(ext_dir)

    def install_extension(self) -> Dict[str, Any]:
        """One-click Chrome extension installer (runs in the background).

        The automation drives Chrome's real chrome://extensions → Load
        unpacked workflow via Windows UI automation and reports progress
        through the event stream.
        """
        thread = getattr(self, "_installer_thread", None)
        if thread is not None and thread.is_alive():
            return {"status": "busy"}
        import threading

        from browser.extension_installer import install_extension as run_install

        self._installer_thread = threading.Thread(
            target=self._run_extension_install, args=(run_install,), daemon=True
        )
        self._installer_thread.start()
        return {"status": "started"}

    def _run_extension_install(self, run_install) -> None:
        """Background runner: forward logs/progress to the frontend events."""
        def emit(line: str) -> None:
            self._event_queue.put_nowait({"type": "log", "message": line})

        def progress(stage: str) -> None:
            self._event_queue.put_nowait({"type": "ext_install", "stage": stage})

        result = run_install(emit=emit, progress=progress)
        self._event_queue.put_nowait({
            "type": "ext_install_done",
            "ok": bool(result.get("ok")),
            "error": result.get("error", ""),
            "extension_dir": result.get("extension_dir", ""),
        })

    def repair_extension(self) -> Dict[str, Any]:
        """Rebuild the on-disk extension copy from the bundled template.

        Fixes the two real-world breakages — a stale ``token.json`` that no
        longer matches this installation, and manifest-referenced files that
        went missing after an upgrade.  Reuses the same materialize/validate
        path the installer uses, so a repair cannot drift from a fresh
        install.  Never raises: the caller is a UI button.
        """
        try:
            from browser.extension_locator import repair_extension as run_repair

            return run_repair()
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("repair_extension failed")
            return {"ok": False, "path": "", "reason": str(exc)}

    def register_protocol(self) -> bool:
        # Explicit user action ("Register dldm:// protocol"): force a rewrite so
        # a stale/legacy command is always replaced by this installation's own
        # "<install dir>\N13.exe" "%1" registration.
        from browser.protocol import register_protocol
        return register_protocol(force=True)

    def unregister_protocol(self) -> bool:
        from browser.protocol import unregister_protocol
        return unregister_protocol()

    def _browser_callback(self, url: str, autostart: bool = False) -> bool:
        """Queue one link delivered by the browser extension's Live Server.

        This is the extension's only way into the application, and it is
        headless: there is no dialog and no console, so every outcome is
        logged and anything the user must know is raised as a toast.  A link
        that arrives here is queued through exactly the same pipeline as one
        added from the New Download dialog — the rules, the category routing and
        the duplicate policy are applied by :meth:`add_download`, so both entry
        points agree on the destination and on what counts as a duplicate.

        Returning ``True`` means "handled".  The Live Server reads ``False`` or
        an exception as "not handled" and downloads the URL itself, outside the
        queue, bypassing rules/duplicates — so a delivery that cannot be queued
        is reported and still counted as handled, never quietly replaced by a
        queue-less second copy.
        """
        url = normalize_url(url)
        if not validate_url(url):
            log.warning("[browser] Extension link rejected (not a usable URL): %s",
                        redact_secrets(url))
            self._event_queue.put_nowait({
                "type": "toast", "kind": "error",
                "title": self._tray_labels().get("toast.rejected", "Link rejected"),
                "message": "That link is not a valid http(s) URL",
            })
            return True
        if not autostart:
            # Cool delivery: let the running UI offer the link in its dialog.
            self._event_queue.put_nowait({"type": "browser_url", "url": url})
            log.info("[browser] Extension link offered to the UI: %s",
                     redact_secrets(url))
            return True
        # Single-instance forwarding / autostart: add directly to the queue.
        try:
            allow, resolve = self._duplicate_policy_args(url, "", "")
            # ``add`` returns the existing task id for a duplicate that is still
            # active, so comparing against the queue is what tells the two apart
            # — and a duplicate that looks like a new download is exactly the
            # kind of delivery the user cannot otherwise explain.
            before = {s.id for s in self._manager.snapshots()}
            task_id = self.add_download(url, allow_duplicate=allow,
                                        resolve_conflict=resolve)
        except Exception as exc:  # a delivery must never vanish silently
            reason = friendly_error_message(exc)
            log.error("[browser] Extension link could not be queued (%s): %s",
                      reason, redact_secrets(url))
            self._event_queue.put_nowait({
                "type": "toast", "kind": "error",
                "title": self._tray_labels().get("toast.add_failed", "Could not add download"),
                "message": reason,
            })
            return True
        # Autostart deliveries are queued directly and do not emit browser_url
        # (which opens the New Download dialog).  They are still authenticated
        # contact from the extension, so let the status pill record the capture
        # instead of leaving it stuck on "Waiting for extension".
        self._event_queue.put_nowait({"type": "extension_activity"})
        if task_id in before:
            log.info("[browser] Extension link already in the queue as task %s: %s",
                     task_id, redact_secrets(url))
            self._event_queue.put_nowait({
                "type": "toast",
                "title": self._tray_labels().get("toast.already_queued", "Already in the queue"),
                "message": url[:80],
            })
            return True
        log.info("[browser] Extension link queued as task %s: %s",
                 task_id, redact_secrets(url))
        self._event_queue.put_nowait({"type": "toast",
                                      "title": self._tray_labels().get("toast.download_added", "Download added"),
                                      "message": url[:80]})
        return True

    def _drain_startup_urls(self) -> None:
        """Process URLs received via dldm:// while the app was starting.

        Runs after TaskManager, rules and the Live Server are ready, so startup
        URLs are added through the normal pipeline (validation, rules,
        categories, duplicate policy, queue, autostart) and are never dropped.
        Every URL either enters the queue or produces an explicit log entry.
        """
        try:
            from core.startup import drain
        except Exception:
            return

        for raw in drain():
            url = normalize_url(raw or "").strip()
            if not url or not validate_url(url):
                log.error("[9][10] Startup URL rejected (invalid): %r", raw)
                continue
            try:
                allow, resolve = self._duplicate_policy_args(url, "", "")
                log.info("[9][10] Processing pending startup URL: %s", url)
                self.add_download(url, allow_duplicate=allow, resolve_conflict=resolve, autostart=True)
                log.info("[11] Autostart requested for startup URL: %s", url)
            except Exception as exc:
                log.error("[9][10] Startup URL failed: %s (%s)", url, exc)

    # ── Shutdown ──────────────────────────────────────────────────
    # One authoritative shutdown path.  It is idempotent and thread-safe, and
    # is invoked by BOTH the frameless X button (window_close) and the
    # pywebview ``closing`` event (covers the OS title bar close / Alt+F4).

    def shutdown(self) -> None:
        """Full safe shutdown: stop transfers, persist, cleanup, destroy window."""
        self._cleanup()
        if self._window:
            try:
                self._window.destroy()
            except Exception:
                pass

    def _on_closing(self) -> None:
        """pywebview ``closing`` event.

        With ``close_to_tray`` the window hides to the tray and the close is
        cancelled; otherwise the graceful shutdown runs and the window closes.
        """
        if getattr(self._config, "close_to_tray", False) and not getattr(self, "_shutdown_done", False):
            if self._window:
                try:
                    self._window.hide()
                except Exception:
                    pass
            return False   # cancel the close
        self._cleanup()
        return None

    def _cleanup(self) -> None:
        """Idempotent, thread-safe teardown shared by both close paths."""
        if getattr(self, "_shutdown_done", False):
            return
        self._shutdown_done = True
        try:
            self._event_push_enabled = False
            self._event_push_queue.put_nowait(None)
        except Exception:
            pass
        # Cancel any pending auto shutdown first: once N13 has exited it can no
        # longer re-validate eligibility, and the safe failure mode is always
        # "the machine stays on".
        try:
            if getattr(self, "_auto_shutdown", None) is not None:
                self._auto_shutdown.shutdown()
        except Exception:
            pass
        try:
            if getattr(self, "_scheduler", None) is not None:
                self._scheduler.stop()
        except Exception:
            pass
        # Stop firing schedules before the manager shuts down, so no due row
        # can try to add a task while workers are being cancelled.
        try:
            if getattr(self, "_scheduled_runner", None) is not None:
                self._scheduled_runner.stop()
        except Exception:
            pass
        # Graceful exit: pause transfers, persist their resumable state, then
        # cancel the paused workers so the process can terminate promptly.
        try:
            self._manager.prepare_for_exit()
        except Exception:
            pass
        self.stop_live_server()
        if getattr(self, "_tray", None) is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
            self._tray = None
        if getattr(self, "_clipboard", None) is not None:
            try:
                self._clipboard.stop()
            except Exception:
                pass
            self._clipboard = None
        try:
            save_config(self._config)
        except Exception:
            pass
        try:
            self._manager.close()
        except Exception:
            pass
        try:
            self._session.close()
        except Exception:
            pass
