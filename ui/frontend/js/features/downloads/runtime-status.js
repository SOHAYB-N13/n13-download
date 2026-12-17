/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Runtime status and speed monitor
   ═══════════════════════════════════════════════════════════════════════════

   Owns the two-second statistics poll, the live speed samples, the sidebar
   speed monitor and the compact Downloads status strip.  It reads task
   snapshots and the psutil-backed system statistics; it never performs a
   transfer or changes engine state.
   ═══════════════════════════════════════════════════════════════════════════ */

/* global Utils, I18N, API, Components, Groups, DownloadsView */

const RuntimeStatus = {
  startPolling(app) {
    let tick = 0;
    const poll = async () => {
      try {
        const [stats, sys] = await Promise.all([API.getStats(), API.getSystemStats()]);
        if (stats) this.renderStats(app, stats, sys || {});
        app._lastStats = stats;
      } catch {}
      // Refresh the extension/server state and queue strip roughly every 10s
      // so a stale "connected" state decays even while the app sits idle.
      if (++tick % 5 === 0) {
        app._refreshServerStatus();
        app._renderQueueStrip();
        // A group's derived state (a window opening, a slot freeing) changes
        // with no project mutation behind it, so it is re-read on the same
        // cadence rather than waiting for an event that will never arrive.
        if (typeof Groups !== "undefined") Groups.refresh();
      }
      setTimeout(poll, 2000);
    };
    poll();
  },

  startSparkline(app) {
    // Name kept for the App delegate/tests that already call it.  The data
    // flow canvases are driven only by the live task speeds.
    const dash = Utils.$id("dashSpeedFlow");
    if (dash) app._spark = Components.speedMeter(dash);
    const side = Utils.$id("sideSpeedFlow");
    if (side) app._sideSpark = Components.speedMeter(side);
    app._peakSpeedBps = 0;
    this.renderSpeedMonitor(app);
  },

  /**
   * Combined throughput of everything currently transferring.
   *
   * Derived from the live task snapshots the event loop already receives
   * (~5 Hz), not from the 2 s statistics poll.
   */
  liveTotalSpeed(app) {
    let total = 0;
    const tasks = app.state.downloads || {};
    for (const id in tasks) {
      const t = tasks[id];
      if (t && t.state === "Downloading") total += t.speed_bps || 0;
    }
    return total;
  },

  renderLiveSpeed(app) {
    // Events already arrive in animation-frame batches; no extra 250 ms timer.
    // Each batch/sample feeds the visualization immediately, preserving every
    // real speed sample the runtime delivers instead of dropping intermediate
    // values. DOM writes are guarded so repeated values are free.
    const total = this.liveTotalSpeed(app);
    const set = (id, val) => {
      const el = Utils.$id(id);
      if (el && el.textContent !== String(val)) el.textContent = val;
    };
    set("stSpeed", Utils.formatSpeed(total));
    this.renderSpeedMonitor(app, total);
    if (app._lastStats) app._lastStats.total_speed_bps = total;
  },

  /** Compact value for the collapsed sidebar rail ("57.6M", "850K"). */
  compactSpeed(bps) {
    if (!bps || bps <= 0) return "0";
    return this.compactSize(bps);
  },

  compactSize(bytes) {
    if (!bytes || bytes <= 0) return "0B";
    const text = Utils.formatSize(bytes);
    const m = text.match(/^([\d.]+)\s*([KMGTP]?)B$/);
    if (!m) return text.replace(" ", "");
    return m[1] + (m[2] || "B");
  },

  /** Repaint the existing sidebar speed monitor from live task snapshots. */
  renderSpeedMonitor(app, total) {
    const root = Utils.$id("sideSpeed");
    if (!root) return;
    const bps = total === undefined || total === null
      ? this.liveTotalSpeed(app)
      : Math.max(0, Number(total) || 0);
    if (bps > (app._peakSpeedBps || 0)) app._peakSpeedBps = bps;

    const paused = !!app.state.queuePaused;
    const state = bps > 0 ? "live" : (paused ? "paused" : "idle");
    const stateLabel = state === "live"
      ? I18N.t("speed.live", "Live")
      : state === "paused"
        ? I18N.t("speed.paused", "Paused")
        : I18N.t("speed.idle", "Idle");

    root.dataset.state = state;
    const set = (id, val, title) => {
      const el = Utils.$id(id);
      if (!el) return;
      if (el.textContent !== String(val)) el.textContent = val;
      if (title != null) el.title = title;
    };
    set("sidebarSpeedVal", Utils.formatSpeed(bps));
    set("sidebarSpeedCompact", this.compactSpeed(bps), Utils.formatSpeed(bps));
    set("sideSpeedState", stateLabel);
    root.setAttribute("aria-label", `${I18N.t("sidebar.total_speed", "Total speed")} ${Utils.formatSpeed(bps)} - ${stateLabel}`);

    const tasks = Object.values(app.state.downloads || {});
    const ACTIVE = ["Downloading", "Analyzing", "Starting", "Merging", "Verifying"];
    set("sidebarActiveCount", tasks.filter((t) => ACTIVE.includes(t.state)).length);
    const peak = Utils.formatSpeed(app._peakSpeedBps || 0);
    set("sidebarPeakSpeed", this.compactSpeed(app._peakSpeedBps || 0), peak);
    const sys = app._lastSysStats || {};
    const session = sys.session_downloaded_display || "0 B";
    set("sidebarSessionData", this.compactSize(sys.session_downloaded || 0), session);

    const limit = Number((app.state.settings && app.state.settings.max_speed_bps) || 0);
    const limitItem = Utils.$id("sidebarLimitItem");
    if (limitItem) {
      limitItem.hidden = !(limit > 0);
      if (limit > 0) {
        set("sidebarSpeedLimit", this.compactSpeed(limit), Utils.formatSpeed(limit));
        limitItem.title = I18N.fmt("speed.limit_value", { speed: Utils.formatSpeed(limit) },
          "Speed limit {speed}");
      }
    }

    this.updateSpeedMeters(app, bps, state);
  },

  /**
   * Map an absolute real throughput (bytes/sec) to the visual ratio in [0, 1].
   *
   * Log scaling across 64 KB/s .. 256 MB/s preserves clearly visible
   * differences between very low, low, medium, high and very high transfers.
   * It intentionally ignores the session peak and speed limit so a new peak
   * never makes different real speeds look the same.
   */
  speedToRatio(bps) {
    const value = Math.max(0, Number(bps) || 0);
    if (value <= 0) return 0;
    const floor = 64 * 1024;
    const ceiling = 256 * 1024 * 1024;
    return Math.max(0, Math.min(1, Math.log1p(value / floor) / Math.log1p(ceiling / floor)));
  },

  /**
   * Paint both data-flow visualizations from the live throughput value.
   *
   * The engine's per-task `speed_bps` (summed by liveTotalSpeed) is the only
   * input.  Each meter smooths/accelerates the mapped ratio internally so
   * speed bursts and drops feel alive without flicker or fake values.
   */
  updateSpeedMeters(app, bps, state) {
    const current = Math.max(0, Number(bps) || 0);
    const ratio = this.speedToRatio(current);
    this._paintSpeedFlow(app, "_sideSpark", "sideSpeedFlow", ratio, state, current);
    this._paintSpeedFlow(app, "_spark", "dashSpeedFlow", ratio, state, current);
  },

  _paintSpeedFlow(app, key, id, ratio, state, bps) {
    let meter = app[key];
    if (!meter || typeof meter.set !== "function") {
      const el = Utils.$id(id);
      if (!el) return;
      meter = Components.speedMeter(el);
      app[key] = meter;
    }
    meter.set(ratio, state, bps);
  },

  renderStats(app, stats, sys) {
    app._lastSysStats = sys || {};
    const today = app.state.history.filter((h) => Utils.isToday(h.finished));
    const todayBytes = today.reduce((s, h) => s + (h.size_bytes || 0), 0);
    const set = (id, val) => { const el = Utils.$id(id); if (el && el.textContent !== String(val)) el.textContent = val; };

    if (!app._statsAnimated) {
      app._statsAnimated = true;
      Components.countUp(Utils.$id("stToday"), today.length);
      Components.countUp(Utils.$id("stActive"), stats.running || 0);
      Components.countUp(Utils.$id("stDone"), stats.completed || 0);
      Components.countUp(Utils.$id("stFailed"), stats.failed || 0);
    } else {
      set("stToday", today.length);
      set("stActive", stats.running || 0);
      set("stDone", stats.completed || 0);
      set("stFailed", stats.failed || 0);
    }
    set("stTodaySub", I18N.fmt("fmt.downloaded", { size: Utils.formatSize(todayBytes) }));
    set("stActiveSub", I18N.fmt("fmt.in_queue", { n: stats.queued || 0 }));
    // Combined speed comes from the live task snapshots rather than the polled
    // total, so it matches the per-row numbers instead of trailing them.
    set("stSpeed", Utils.formatSpeed(this.liveTotalSpeed(app)));
    set("stSpeedPeak", I18N.fmt("fmt.connections_live", { n: stats.running || 0, s: stats.running === 1 ? "" : "s" }));
    set("stNetwork", sys.session_downloaded_display || "0 B");
    // A missing/unreachable download folder now reports "unknown" instead of
    // zero, so "0 B free" is never shown for a disk we could not query.
    set("stDisk", sys.disk_total ? sys.disk_free_display : I18N.t("fmt.unknown", "-"));
    set("stDiskSub", sys.disk_total ? I18N.fmt("fmt.of_used", { used: sys.disk_used_display, total: sys.disk_total_display }) : "");

    const ring = Utils.$id("diskRing");
    if (ring && sys.disk_total) {
      const pct = Utils.clamp(sys.disk_percent || 0, 0, 100);
      ring.style.setProperty("--p", pct);
      ring.classList.toggle("warn", pct > 90);
    }
    const sbSpeed = Utils.$id("sidebarSpeedVal");
    if (sbSpeed) sbSpeed.textContent = Utils.formatSpeed(this.liveTotalSpeed(app));
    this.renderSpeedMonitor(app);
    this.paintStatusBar(app, sys);
  },

  /**
   * Bottom strip for the Downloads workspace. Everything here is evidence the
   * app already has: task totals, the queue gate, and the psutil-backed system
   * stats poll. Missing values are shown as "-", never invented.
   */
  paintStatusBar(app, sys) {
    const bar = Utils.$id("dlStatusBar");
    if (!bar) return;
    const s = sys || app._lastSysStats || {};
    const tasks = (typeof DownloadsView !== "undefined")
      ? DownloadsView.groupTasks(app)
      : Object.values(app.state.downloads || {});
    const count = tasks.length;
    const total = tasks.reduce((n, t) => n + (Number(t.total) || 0), 0);
    const set = (id, val) => {
      const el = Utils.$id(id);
      if (el && el.textContent !== String(val)) el.textContent = val;
    };
    set("dlStatCount", count);
    set("dlStatSize", Utils.formatSize(total));
    set("dlStatRam", typeof s.ram_percent === "number" ? Math.round(s.ram_percent) + "%" : "-");
    set("dlStatDisk", s.disk_known ? Math.round(s.disk_percent || 0) + "%" : "-");

    const paused = !!app.state.queuePaused;
    const ready = !!app._lastStats;
    bar.dataset.state = paused ? "paused" : (ready ? "ready" : "starting");
    set("dlStatReadyText", paused
      ? I18N.t("status.queue_paused", "Queue paused")
      : ready
        ? I18N.t("status.ready", "Ready")
        : I18N.t("status.starting", "Starting."));
  },
};
