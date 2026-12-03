/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Queue strip and queue controls
   ═══════════════════════════════════════════════════════════════════════════

   Renders the optional queue-constraint strip and owns the quick limit,
   scheduler and auto-shutdown editors.  The scheduler and shutdown controls
   live as cards in the Downloads heading; this module only reflects their
   state.  Task state remains owned by DownloadsView.
   ═══════════════════════════════════════════════════════════════════════════ */

/* global Utils, I18N, API, Components, Events, DownloadsView */

const DownloadsQueue = {
  renderQueueStrip(app) {
    // The strip counts rows, so it has nothing to say while the whole list is
    // empty.  The same rule also hides the filter/sort/bulk toolbar.
    DownloadsView.syncEmptyChrome(app);
    const all = DownloadsView.taskArray(app);
    const ACTIVE = ["Downloading", "Analyzing", "Starting", "Merging", "Verifying"];
    const active = all.filter((t) => ACTIVE.includes(t.state));
    const waiting = all.filter((t) => t.state === "Queued");
    const failed = all.filter((t) => ["Failed", "Cancelled", "Stopped"].includes(t.state));

    const set = (id, v) => { const el = Utils.$id(id); if (el) el.textContent = v; };
    set("qsActive", active.length);
    set("qsWaiting", waiting.length);
    set("qsSpeed", Utils.formatSpeed(active.reduce((s, t) => s + (t.speed_bps || 0), 0)));

    const limit = (app.state.settings && app.state.settings.max_speed_bps) || 0;
    const limitBtn = Utils.$id("qsLimitBtn");
    if (limitBtn) {
      limitBtn.textContent = limit > 0 ? Utils.formatSpeed(limit) : I18N.t("dlg.unlimited", "Unlimited");
      limitBtn.classList.toggle("warn", limit > 0);
    }

    const sched = app.state.settings || {};
    const schedBtn = Utils.$id("qsSchedBtn");
    if (schedBtn) {
      const on = !!sched.scheduler_enabled;
      const label = app._scheduleLabel(sched);
      // The row keeps its static label; only the value line is rewritten.
      const schedValue = Utils.$id("qsSchedValue");
      if (schedValue) schedValue.textContent = label;
      else schedBtn.textContent = label;
      schedBtn.classList.toggle("good", on);
    }

    const shutBtn = Utils.$id("qsShutdownBtn");
    if (shutBtn) {
      // Render the *runtime* state, never the preference alone: "the toggle is
      // On" and "a shutdown is counting down" are different facts.
      const as = app.state.autoShutdown;
      const enabled = as ? !!as.enabled : !!sched.shutdown_when_done;
      const state = as ? as.state : (enabled ? "Armed" : "Disabled");
      const stateLabel = Events.autoShutdownStateLabel(state);
      const shutValue = Utils.$id("qsShutdownValue");
      if (shutValue) shutValue.textContent = stateLabel;
      else shutBtn.textContent = stateLabel;
      shutBtn.classList.toggle("warn", state === "Countdown" || state === "Blocked");
      shutBtn.classList.toggle("good", state === "Armed" || state === "Waiting");
      shutBtn.setAttribute("aria-pressed",
        String(state === "Armed" || state === "Waiting" || state === "Countdown"));
      const reason = as ? (as.cancel_reason || as.reason) : "";
      const reasonTxt = Events.autoShutdownReasonLabel(reason);
      const sourceTxt = (as && as.armed_by_task)
        ? I18N.t("queue.shutdown_after_downloads", "Shut down after these downloads")
        : "";
      shutBtn.setAttribute("data-tip", sourceTxt
        ? `${I18N.t("queue.auto_shutdown", "Auto shutdown")} · ${sourceTxt}`
        : reasonTxt
          ? `${I18N.t("queue.auto_shutdown", "Auto shutdown")} · ${reasonTxt}`
          : I18N.t("queue.auto_shutdown_tip", "Shut down the computer when all downloads finish"));
    }
    // The countdown banner is driven entirely by the runtime state.
    Events.syncShutdownCountdown(app);

    // The queue-gate banner is driven entirely by the runtime state too.  A
    // paused queue must never be invisible: nothing starting with no
    // explanation reads as a hung app.
    const strip = Utils.$id("queueStrip");
    if (strip) strip.classList.toggle("paused", !!app.state.queuePaused);
    const pausedBanner = Utils.$id("qsQueuePausedBanner");
    if (pausedBanner) pausedBanner.hidden = !app.state.queuePaused;

    const retryBtn = Utils.$id("qsRetryFailed");
    if (retryBtn) {
      retryBtn.hidden = failed.length === 0;
      const lbl = Utils.$id("qsRetryLabel");
      if (lbl) lbl.textContent = `${I18N.t("queue.retry_failed", "Retry failed")} (${failed.length})`;
    }

    // Automation lives in the heading cards, so the strip is only a place for
    // an *active* speed cap.  Hide it when no limit is set.
    const limitWrap = Utils.$id("qsLimitWrap");
    if (limitWrap) limitWrap.hidden = !(limit > 0);
    if (strip) strip.hidden = DownloadsView.taskArray(app).length === 0 || !(limit > 0);
  },

  /** Quick global bandwidth-cap editor driven from the queue strip. */
  async editGlobalLimit(app) {
    const current = (app.state.settings && app.state.settings.max_speed_bps) || 0;
    const bps = await Components.speedLimitDialog(current, I18N.t("queue.speed_limit", "Global limit"));
    if (bps === null) return;
    try {
      await API.updateSettings({ max_speed_bps: bps });
      app.state.settings = { ...(app.state.settings || {}), max_speed_bps: bps };
      app._renderQueueStrip();
      Components.toast(
        I18N.t("toast.speed_limit_set", "Speed limit updated"),
        bps > 0 ? Utils.formatSpeed(bps) : I18N.t("dlg.unlimited", "Unlimited"),
        "success", 2400);
    } catch (e) {
      API.logJs("global limit: " + String(e));
    }
  },

  /** Label for the current schedule, shared by the queue strip and toasts. */
  scheduleLabel(app, s = app.state.settings || {}) {
    if (!s.scheduler_enabled) return I18N.t("queue.off", "Off");
    const start = s.schedule_start_time || "";
    const stop = s.schedule_stop_time || "";
    // End time is optional — without it the window runs from the start time
    // onwards (days selection still applies).
    const win = (start && stop) ? `${start}–${stop}`
      : start ? I18N.fmt("queue.from_time", { t: start }, `from ${start}`)
      : I18N.t("queue.on", "On");
    const days = Array.isArray(s.schedule_days) ? s.schedule_days : [];
    // Only mention days when they actually narrow the window.
    return days.length ? `${win} · ${days.length}/7` : win;
  },

  /** Quick scheduler editor driven from the queue strip (never leaves the page). */
  async editScheduler(app) {
    const s = app.state.settings || {};
    const res = await Components.schedulerDialog(s);
    if (res === null) return;   // cancelled or closed — discard everything
    try {
      await API.updateSettings({
        scheduler_enabled: res.enabled,
        schedule_start_time: res.start,
        schedule_stop_time: res.stop,
        schedule_days: res.days,
      });
      app.state.settings = {
        ...s,
        scheduler_enabled: res.enabled,
        schedule_start_time: res.start,
        schedule_stop_time: res.stop,
        schedule_days: res.days,
      };
      app._renderQueueStrip();
      Components.toast(
        I18N.t("toast.scheduler_set", "Scheduler updated"),
        app._scheduleLabel(),
        "success", 2400);
    } catch (e) {
      API.logJs("scheduler: " + String(e));
    }
  },

  /**
   * Auto-shutdown toggle driven from the queue strip (persisted).
   *
   * Turning it off while a countdown is live cancels the pending Windows
   * shutdown — the backend owns that logic, this only asks for it.
   */
  async toggleShutdown(app) {
    const as = app.state.autoShutdown;
    // The controller's arm can come from the global preference, a project
    // completion action, or a per-download request.  Clicking the strip button
    // cancels whichever one is live; it only arms the global preference when
    // nothing at all is armed.
    const live = !!as && (!!as.enabled || !!as.session_arm || !!as.pending);
    const on = !live;
    try {
      const status = live
        ? await API.cancelAutoShutdown()
        : await API.setAutoShutdown(true);
      if (status) Events.applyAutoShutdown(app, status);
      else app._renderQueueStrip();
      Components.toast(
        I18N.t("queue.auto_shutdown", "Auto shutdown"),
        on ? I18N.t("toast.shutdown_on", "The computer will shut down when all downloads finish")
           : I18N.t("toast.shutdown_off", "Auto shutdown turned off"),
        on ? "warning" : "info", 3000);
    } catch (e) {
      API.logJs("auto shutdown: " + String(e));
    }
  },

  /**
   * Cancel a pending shutdown.  The backend aborts the Windows shutdown,
   * disarms the preference (so it cannot immediately re-arm) and reports the
   * resulting state.
   */
  async cancelShutdown(app) {
    try {
      const status = await API.cancelAutoShutdown();
      if (status) Events.applyAutoShutdown(app, status);
      else app._renderQueueStrip();
      Components.toast(
        I18N.t("toast.shutdown_cancelled", "Auto shutdown cancelled"),
        I18N.t("auto_shutdown.reason.user_cancelled", "Cancelled by you"),
        "info", 4000);
    } catch (e) {
      API.logJs("cancel shutdown: " + String(e));
    }
  },
};
