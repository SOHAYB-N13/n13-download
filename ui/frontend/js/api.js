/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Python Bridge API
   ═══════════════════════════════════════════════════════════════════════════ */

const API = {
  _ready: false,

  get available() {
    return !!(window.pywebview && window.pywebview.api);
  },

  async _call(method, ...args) {
    try {
      if (this.available) {
        return await window.pywebview.api[method](...args);
      }
      return null;
    } catch (err) {
      if (!this._ready) return null;
      console.error(`API call ${method} failed:`, err);
      return null;
    }
  },

  async ready() {
    this._ready = true;
  },

  // ── Event polling ────────────────────────────────────────────────

  async pollEvents() { return this._call("poll_events"); },
  async setEventPush(enabled) {
    if (!this.available) return null;
    const api = window.pywebview && window.pywebview.api;
    if (!api || typeof api.set_event_push !== "function") return null;
    return this._call("set_event_push", !!enabled);
  },
  async getDownloads() { return this._call("get_downloads"); },
  async getDownload(id) { return this._call("get_download", id); },
  async getHistory() { return this._call("get_history"); },
  async clearHistory() { return this._call("clear_history"); },
  async removeHistoryEntry(taskId) { return this._call("remove_history_entry", taskId); },
  async clearFinished() { return this._call("clear_finished"); },

  // ── Download actions ──────────────────────────────────────────────

  async addDownload(url, directory, label, checksum, autostart, category, allowDuplicate, resolveConflict, size, contentType, projectId, scheduleStart, scheduleEnd, shutdownWhenDone, boostMode) {
    return this._call("add_download", url, directory || "", label || "", checksum || "", autostart !== false, category || "", !!allowDuplicate, resolveConflict || "", Math.max(0, Math.round(size || 0)), contentType || "", projectId || "", scheduleStart || "", scheduleEnd || "", !!shutdownWhenDone, boostMode || "");
  },
  async getBoostAvailability(url) { return this._call("get_boost_availability", url || ""); },
  async resolveDestination(baseDir, category) {
    return this._call("resolve_destination", baseDir || "", category || "");
  },
  async checkDuplicate(url, directory, filename) {
    return this._call("check_duplicate", url, directory || "", filename || "");
  },
  async addBatch(urls, directory, projectId) { return this._call("add_batch", urls, directory, projectId || ""); },
  async addBatchReport(urls, directory, projectId, autostart = true) {
    return this._call("add_batch_report", urls, directory || "", projectId || "", !!autostart);
  },
  async parseBatchUrls(text) { return this._call("parse_batch_urls", text || ""); },
  async pauseDownload(id) { return this._call("pause_download", id); },
  async resumeDownload(id) { return this._call("resume_download", id); },
  async cancelDownload(id) { return this._call("cancel_download", id); },
  async retryDownload(id) { return this._call("retry_download", id); },
  async removeDownload(id) { return this._call("remove_download", id); },
  async pauseAll() { return this._call("pause_all"); },
  async resumeAll() { return this._call("resume_all"); },
  async startTask(id) { return this._call("start_task", id); },

  // ── Queue gate ────────────────────────────────────────────────────
  // A *runtime* state, distinct from any task's Paused status: it stops new
  // downloads starting without touching the ones in flight.  The UI renders
  // `getQueueStatus()` rather than inferring anything from a button press.
  async pauseQueue() { return this._call("pause_queue"); },
  async resumeQueue() { return this._call("resume_queue"); },
  async getQueueStatus() { return this._call("get_queue_status"); },
  async openFolder(id) { return this._call("open_folder", id); },
  async openFile(id) { return this._call("open_file", id); },
  async openFileFromHistory(entry) { return this._call("open_file_from_history", entry); },
  async openFileAt(path) { return this._call("open_file_at", path); },
  async redownload(id) { return this._call("redownload", id); },
  async openPath(path) { return this._call("open_path", path); },
  async deleteFile(taskId) { return this._call("delete_file", taskId); },
  async moveTask(id, delta) { return this._call("move_task", id, delta); },
  async reorderTasks(ids, position) {
    return this._call("reorder_tasks", ids || [], position === undefined ? null : position);
  },
  async moveTaskTo(id, position) { return this._call("move_task_to", id, position); },
  async moveToTop(id) { return this._call("move_to_top", id); },
  async moveToBottom(id) { return this._call("move_to_bottom", id); },
  async queuePlan() { return this._call("queue_plan"); },
  async setPriority(id, priority) { return this._call("set_priority", id, priority); },
  async renameDownload(id, newName) { return this._call("rename_download", id, String(newName)); },
  async setTaskSpeedLimit(id, bps) { return this._call("set_task_speed_limit", id, Math.max(0, Math.round(bps || 0))); },
  async retryFailed() { return this._call("retry_failed"); },
  async clearFailed() { return this._call("clear_failed"); },
  async clearCompleted() { return this._call("clear_completed"); },

  // ── Projects ──────────────────────────────────────────────────────
  // Unlike the older bridge calls, every one of these returns an envelope:
  //   { ok: true, ... }  or  { ok: false, error, message, field }
  // so the UI has exactly one project response shape to render. `error` is a
  // machine-readable code the frontend translates; `message` is an English
  // fallback for the log.
  async getProjects() { return this._call("get_projects"); },
  async getProject(id) { return this._call("get_project", id); },
  async getProjectGates() { return this._call("get_project_gates"); },
  async getProjectAdmission(taskId) { return this._call("get_project_admission", taskId); },
  async createProject(name, description, directory, maxConcurrent, schedule, completionAction) {
    return this._call("create_project", String(name || ""), description || "", directory || "",
      Math.max(0, Math.round(maxConcurrent || 0)), schedule || null, completionAction || "none");
  },
  async updateProject(id, fields) { return this._call("update_project", id, fields || {}); },
  async renameProject(id, name) { return this._call("rename_project", id, String(name || "")); },
  async pauseProject(id) { return this._call("pause_project", id); },
  async resumeProject(id) { return this._call("resume_project", id); },
  async deleteProject(id, mode, confirmFiles) {
    return this._call("delete_project", id, mode || "keep_tasks", !!confirmFiles);
  },
  async stopProjectTasks(id) { return this._call("stop_project_tasks", id); },
  async assignTasksToProject(taskIds, projectId) {
    return this._call("assign_tasks_to_project", taskIds || [], projectId);
  },

  // ── URL validation & probing ──────────────────────────────────────

  async validateUrl(url) { return this._call("validate_url", url); },
  async probeUrl(url) { return this._call("probe_url", url); },
  async analyzeUrl(url) { return this._call("analyze_url", url); },

  // ── Settings ──────────────────────────────────────────────────────

  async getSettings() { return this._call("get_settings"); },
  async updateSettings(settings) { return this._call("update_settings", settings); },
  async selectDirectory() { return this._call("select_directory"); },
  async selectFile() { return this._call("select_file"); },
  async readTextFile(path) { return this._call("read_text_file", path); },

  // ── Theme / UI preferences ────────────────────────────────────────

  async getThemeConfig() { return this._call("get_theme_config"); },
  async saveThemeConfig(prefs) { return this._call("save_theme_config", prefs); },

  // ── Dashboard ─────────────────────────────────────────────────────

  async getStats() { return this._call("get_stats"); },
  async getSystemStats() { return this._call("get_system_stats"); },
  async getAnalytics() { return this._call("get_analytics"); },

  // ── Browser integration ───────────────────────────────────────────

  async startLiveServer() { return this._call("start_live_server"); },
  async stopLiveServer() { return this._call("stop_live_server"); },
  async liveServerStatus() { return this._call("live_server_status"); },
  async schedulerStatus() { return this._call("scheduler_status"); },

  // ── Auto shutdown ─────────────────────────────────────────────────
  // Runtime state lives in the backend controller; the UI renders it instead
  // of inferring anything from the `shutdown_when_done` preference.
  async getAutoShutdownStatus() { return this._call("get_auto_shutdown_status"); },
  async setAutoShutdown(enabled) { return this._call("set_auto_shutdown", !!enabled); },
  async cancelAutoShutdown() { return this._call("cancel_auto_shutdown"); },
  async clipboardStatus() { return this._call("clipboard_status"); },
  // Native clipboard read — used when the WebView denies navigator.clipboard.
  async readClipboardUrl() { return this._call("read_clipboard_url"); },
  async createExtension() { return this._call("create_extension"); },
  async installExtension() { return this._call("install_extension"); },
  async repairExtension() { return this._call("repair_extension"); },
  async registerProtocol() { return this._call("register_protocol"); },
  async unregisterProtocol() { return this._call("unregister_protocol"); },

  // ── Download rules ─────────────────────────────────────────────────

  async getRules() { return this._call("get_rules"); },
  async addRule(rule) { return this._call("add_rule", rule); },
  async updateRule(id, fields) { return this._call("update_rule", id, fields); },
  async deleteRule(id) { return this._call("delete_rule", id); },
  async duplicateRule(id) { return this._call("duplicate_rule", id); },
  async reorderRules(ids) { return this._call("reorder_rules", ids); },
  async testRule(url) { return this._call("test_rule", url); },

  // ── Pattern scan ──────────────────────────────────────────────────

  async scanPattern(pattern, directory, start, padding) {
    return this._call("scan_pattern", pattern, directory || "", start ?? 1, padding ?? 2);
  },
  // Discovery-only preview: no tasks are created.
  async scanPatternPreview(pattern, start, padding) {
    return this._call("scan_pattern_preview", pattern, start ?? 1, padding ?? 2);
  },
  async cancelPatternScan() { return this._call("cancel_scan"); },

  // ── One-shot schedules ──────────────────────────────────────────
  async scheduleDownloads(urls, directory, projectId, localTime, tzName, autostart = true) {
    return this._call("schedule_downloads", urls, directory || "", projectId || "",
      localTime, tzName || "", !!autostart);
  },
  async listScheduled(status) { return this._call("list_scheduled", status || ""); },
  async getMissedSchedules() { return this._call("get_missed_schedules"); },
  async cancelScheduled(id) { return this._call("cancel_scheduled", id); },
  async rescheduleScheduled(id, localTime, tzName) {
    return this._call("reschedule_scheduled", id, localTime, tzName || "");
  },
  async pauseScheduled(id) { return this._call("pause_scheduled", id); },
  async resumeScheduled(id) { return this._call("resume_scheduled", id); },
  async startScheduledNow(id) { return this._call("start_scheduled_now", id); },

  // ── Window controls (frameless) ───────────────────────────────────

  async winMinimize() { return this._call("window_minimize"); },
  async winToggleMaximize() { return this._call("window_toggle_maximize"); },
  async winClose() { return this._call("window_close"); },
  async winSetBounds(x, y, w, h) { return this._call("window_set_bounds", x, y, w, h); },

  // ── System ────────────────────────────────────────────────────────

  async getVersion() { return this._call("get_version"); },
  async shutdown() { return this._call("shutdown"); },
  async logJs(msg) { return this._call("log_js", String(msg)); },

  // ── Updates ───────────────────────────────────────────────────────

  async getUpdateSettings() { return this._call("get_update_settings"); },
  async setAutoUpdateCheck(enabled) { return this._call("set_auto_update_check", !!enabled); },
  async checkForUpdates(manual) { return this._call("check_for_updates", !!manual); },
  async getUpdateState() { return this._call("get_update_state"); },
  async downloadUpdate() { return this._call("download_update"); },
  async cancelUpdateDownload() { return this._call("cancel_update_download"); },
  async installUpdate(restart) { return this._call("install_update", restart !== false); },
  async skipUpdateVersion(version) { return this._call("skip_update_version", String(version)); },
  async clearSkippedUpdate() { return this._call("clear_skipped_update"); },
};
