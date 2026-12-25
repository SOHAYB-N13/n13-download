/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Feature: Add Download (dialog)
   ═══════════════════════════════════════════════════════════════════════════

   The New Download dialog: URL entry with debounced validation + probing,
   category selection, folder routing, advanced options (checksum /
   autostart) and the duplicate-policy conflict resolution flow.

   Extracted verbatim from app.js (Phase 6).  `App.openNewDownload` and
   `App._addDownloadResolvingConflict` delegate here.
   ═══════════════════════════════════════════════════════════════════════════ */

/* global Utils, API, I18N, Components */

const AddDownload = {
  async open(app, prefillUrl = null, { paste = false } = {}) {
    try {
      const L = (k, f) => I18N.t(k, f);
      const settings = app.state.settings || (await API.getSettings()) || {};
      const baseDir = settings.download_dir || "";
      // Exactly the categories `core/analyzer.detect_category` can return, in
      // the order the Downloads strip shows them.  `Utils.categoryFor` maps a
      // filename to one of these, so every auto-detected value must have a chip
      // here — otherwise the Category row shows nothing selected while the
      // destination folder silently changes to match the hidden value.
      // The list is read from `Utils` rather than repeated here so this dialog
      // and the Downloads strip can never disagree about the vocabulary.
      const categories = Utils.CATEGORY_ORDER;

      // Projects are optional: an empty list just means the selector is hidden
      // and the backend files the download under the Default project.  Never
      // block adding a download because the project list failed to load.
      let projects = Array.isArray(app.state.projects) ? app.state.projects.slice() : [];
      if (!projects.length) {
        try {
          const res = await API.getProjects();
          if (res && res.ok && Array.isArray(res.projects)) projects = res.projects;
        } catch { /* fall through to no selector */ }
      }

      const dlg = Components.showModal(`
      <div class="nd">
        <div class="nd-url-wrap">
          <span class="nd-url-ico">${Utils.icon("link", 17)}</span>
          <input id="ndUrl" class="input nd-url" type="url" placeholder="${L("dlg.url_placeholder", "Paste a download link…  https://")}" autocomplete="off" spellcheck="false" aria-label="${L("dlg.url_placeholder", "Download URL")}">
          <button class="icon-btn nd-paste" id="ndPaste" data-tip="${L("dlg.paste", "Paste from clipboard")}" aria-label="${L("dlg.paste", "Paste from clipboard")}">${Utils.icon("paste", 15)}</button>
        </div>
        <p class="nd-error" id="ndError" hidden></p>

        <div class="nd-detect" id="ndDetect" hidden>
          <div class="nd-detect-ico" id="ndDetectIco">${Utils.icon("file", 20)}</div>
          <div class="nd-detect-info">
            <div class="nd-detect-name" id="ndDetectName"></div>
            <div class="nd-detect-meta" id="ndDetectMeta"></div>
          </div>
          <span class="nd-resume" id="ndResume" hidden>${Utils.icon("bolt", 13)} ${L("dlg.resumable", "Resumable")}</span>
        </div>
        <div class="nd-detect nd-probing" id="ndProbing" hidden>
          <span class="sk sk-box" style="width:40px;height:40px;border-radius:12px"></span>
          <div style="flex:1;display:flex;flex-direction:column;gap:8px">
            <span class="sk sk-line w60"></span><span class="sk sk-line w35"></span>
          </div>
        </div>

        <div class="nd-grid">
          <div class="field">
            <label class="field-label" for="ndName">${L("dlg.file_name", "File name")}</label>
            <input id="ndName" class="input" type="text" placeholder="${L("dlg.file_name_placeholder", "Detected automatically")}" autocomplete="off">
          </div>
          <div class="field">
            <label class="field-label">${L("dlg.category", "Category")}</label>
            <div class="nd-cats" id="ndCats">
              ${categories.map((c) => `<button class="cat-chip${c === "Other" ? " active" : ""}" data-cat="${c}">${Utils.categoryLabel(c)}</button>`).join("")}
            </div>
          </div>
          ${projects.length ? `
          <div class="field">
            <label class="field-label" for="ndProject">${L("dlg.project", "Project")}</label>
            <select id="ndProject" class="input">
              ${projects.map((p) => `<option value="${Utils.escapeHtml(p.id)}">${Utils.escapeHtml(p.name)}</option>`).join("")}
            </select>
          </div>` : ""}
          <div class="field">
            <label class="field-label" for="ndDir">${L("dlg.save_to", "Save to")}</label>
            <div class="input-join">
              <input id="ndDir" class="input" type="text" value="${Utils.escapeHtml(baseDir)}" autocomplete="off">
              <button class="btn btn-ghost" id="ndBrowse">${Utils.icon("folder", 15)} ${L("dlg.browse", "Browse")}</button>
            </div>
          </div>
        </div>

        <button class="nd-adv-toggle" id="ndAdvToggle" aria-expanded="false">
          ${Utils.icon("chevronRight", 14)} ${L("dlg.advanced", "Advanced options")}
        </button>
        <div class="nd-adv" id="ndAdv" hidden>
          <div class="field">
            <label class="field-label" for="ndChecksum">${L("dlg.checksum", "Checksum")} <span class="field-opt">${L("dlg.checksum_hint", "MD5 or SHA-256, optional")}</span></label>
            <input id="ndChecksum" class="input mono" type="text" placeholder="e.g. 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08" autocomplete="off" spellcheck="false">
          </div>
          <label class="switch-row">
            <span class="switch"><input type="checkbox" id="ndAutostart" checked><span class="switch-track"></span></span>
            <span class="switch-text">${L("dlg.start_immediately", "Start immediately")}<span class="switch-hint" id="ndStartHint">${L("dlg.start_off", "Off — add to the queue without starting")}</span></span>
          </label>
          <div class="nd-sched">
            <div class="nd-sched-head">
              <span class="field-label">${L("dlg.schedule", "Schedule")}</span>
              <span class="field-opt">${L("dlg.time_unset_hint", "00:00 = not set")}</span>
            </div>
            <div class="nd-sched-times">
              <div class="field">
                <label class="field-label" for="ndStart">${L("dlg.start_time", "Start time")}</label>
                <input id="ndStart" class="input" type="time" value="00:00" step="60">
              </div>
              <div class="field">
                <label class="field-label" for="ndEnd">${L("dlg.end_time", "End time")}</label>
                <input id="ndEnd" class="input" type="time" value="00:00" step="60">
              </div>
            </div>
            <p class="nd-error" id="ndSchedError" hidden></p>
          </div>
          <label class="switch-row">
            <span class="switch"><input type="checkbox" id="ndShutdown"><span class="switch-track"></span></span>
            <span class="switch-text">${L("dlg.shutdown_after", "Shut down computer after downloads finish")}<span class="switch-hint">${L("dlg.shutdown_after_hint", "Only after every download succeeds")}</span></span>
          </label>
        </div>
      </div>`,
        { title: L("dlg.add_download", "New download"), subtitle: L("dlg.add_file_by_url", "Add a file by URL"), width: 620 });

      dlg.setFooter(`
      <button class="btn btn-ghost" id="ndCancel">${L("dlg.cancel_btn", "Cancel")}</button>
      <button class="btn btn-primary btn-lg" id="ndGo" disabled>${Utils.icon("download", 16)} <span id="ndGoLabel">${L("dlg.download_btn", "Download")}</span></button>`);

      const el = {
        url: dlg.qs("#ndUrl"), name: dlg.qs("#ndName"), dir: dlg.qs("#ndDir"),
        checksum: dlg.qs("#ndChecksum"), autostart: dlg.qs("#ndAutostart"),
        start: dlg.qs("#ndStart"), end: dlg.qs("#ndEnd"), shutdown: dlg.qs("#ndShutdown"),
        schedErr: dlg.qs("#ndSchedError"), startHint: dlg.qs("#ndStartHint"),
        err: dlg.qs("#ndError"), detect: dlg.qs("#ndDetect"), probing: dlg.qs("#ndProbing"),
        detectName: dlg.qs("#ndDetectName"), detectMeta: dlg.qs("#ndDetectMeta"),
        detectIco: dlg.qs("#ndDetectIco"), resume: dlg.qs("#ndResume"),
        go: dlg.qs("#ndGo"), goLabel: dlg.qs("#ndGoLabel"),
        cats: dlg.qs("#ndCats"), project: dlg.qs("#ndProject"),
      };

      // The open group is the natural default: a user who is looking at
      // "TV Series" and presses Add means TV Series, not the Default group.
      // Match on the `is_default` flag rather than position, so the backend's
      // ordering rule can change safely.
      const activeId = app.state.activeProject;
      const initialProject =
        (activeId && activeId !== "all" && projects.find((p) => p.id === activeId))
        || projects.find((p) => p.is_default)
        || projects[0]
        || null;

      const model = {
        valid: false, normalized: "", nameTouched: false, dirTouched: false,
        category: "Other", baseDir, probing: 0, validating: 0,
        size: 0, contentType: "",
        projectId: initialProject ? initialProject.id : "",
        schedule: { ok: true, error: "", start: "", end: "" },
      };

      /** The folder a project routes to, falling back to the global setting. */
      const rootFor = (projectId) => {
        const p = projects.find((x) => x.id === projectId);
        return (p && p.directory) ? p.directory : baseDir;
      };

      const updateGo = () => {
        el.go.disabled = !(model.valid && model.schedule.ok);
      };

      const setValid = (ok, msg = "") => {
        model.valid = ok;
        updateGo();
        el.err.hidden = ok || !msg;
        el.err.textContent = msg;
        el.url.classList.toggle("invalid", !ok && !!msg);
      };

      // The folder field is seeded from the backend's own resolution so this
      // dialog, a browser-extension delivery and a batch add can never disagree
      // about where the file goes.  The backend also knows whether a configured
      // per-category folder is actually available, so it is the only place that
      // can answer honestly.  A folder the user typed or browsed to still wins,
      // and a stale reply can never overwrite a newer one.
      let dirTicket = 0;
      const syncDir = async () => {
        if (model.dirTouched) return;
        const ticket = ++dirTicket;
        const cat = model.category;
        // Paint the local rule first (identical to the backend's automatic
        // routing) so the field is never blank and a submit can never race an
        // empty value.  Every current category, including Other, has a folder.
        el.dir.value = cat
          ? model.baseDir.replace(/[\\/]+$/, "") + "\\" + cat
          : model.baseDir;
        let res = null;
        try { res = await API.resolveDestination(model.baseDir, cat); } catch { /* keep the local value */ }
        if (ticket !== dirTicket || model.dirTouched) return;
        if (res && res.directory) el.dir.value = res.directory;
      };

      const applyCategory = (cat) => {
        model.category = cat;
        Utils.$qa(".cat-chip", el.cats).forEach((c) => c.classList.toggle("active", c.dataset.cat === cat));
        syncDir();
      };

      const probe = Utils.debounce(async () => {
        const raw = el.url.value.trim();
        el.detect.hidden = true;
        if (!raw) { setValid(false); el.probing.hidden = true; return; }
        const validationTicket = ++model.validating;
        const v = await API.validateUrl(raw);
        // A later keystroke (or a cleared field) invalidates this reply.
        // Without the ticket, a slow response could enable Download for a URL
        // the user already replaced.
        if (validationTicket !== model.validating || el.url.value.trim() !== raw) return;
        if (!v || !v.valid) { setValid(false, L("dlg.valid_url_error", "Enter a valid http:// or https:// link")); return; }
        model.normalized = v.normalized;
        setValid(true);

        const ticket = ++model.probing;
        el.probing.hidden = false;
        const res = await API.probeUrl(v.normalized);
        if (ticket !== model.probing) return;   // stale response
        el.probing.hidden = true;
        if (res && res.ok) {
          const fname = res.filename || Utils.fileName({ url: v.normalized });
          model.size = Number(res.size) || 0;
          model.contentType = res.content_type || "";
          el.detect.hidden = false;
          el.detectName.textContent = fname;
          el.detectMeta.textContent =
            (res.size_display ? res.size_display : L("dlg.unknown_size", "Unknown size")) +
            (Utils.hostOf(v.normalized) ? " · " + Utils.hostOf(v.normalized) : "");
          el.detectIco.innerHTML = Utils.fileIcon(fname, 20);
          el.resume.hidden = !res.range;
          if (!model.nameTouched) el.name.value = fname;
          // The backend probe classifies with filename AND MIME type when it
          // has one; the extension fallback covers older hosts.
          applyCategory(res.category || Utils.categoryFor(fname));
        } else {
          el.detect.hidden = false;
          el.detectName.textContent = Utils.fileName({ url: v.normalized });
          el.detectMeta.textContent = (res && res.error) ? res.error : L("dlg.could_not_inspect", "Could not inspect this link");
          el.detectIco.innerHTML = Utils.icon("file", 20);
          el.resume.hidden = true;
          if (!model.nameTouched) el.name.value = Utils.fileName({ url: v.normalized });
        }
      }, 550);

      // Any edit immediately invalidates the previous value: Go must not stay
      // enabled from an older URL during the 550 ms validation debounce.
      el.url.addEventListener("input", () => {
        model.validating++;
        model.normalized = "";
        el.detect.hidden = true;
        setValid(false);
        probe();
      });
      el.url.addEventListener("keydown", (e) => { if (e.key === "Enter" && !el.go.disabled) el.go.click(); });
      el.name.addEventListener("input", () => { model.nameTouched = true; });
      el.dir.addEventListener("input", () => { model.dirTouched = true; model.baseDir = el.dir.value; });
      el.name.addEventListener("keydown", (e) => { if (e.key === "Enter" && !el.go.disabled) el.go.click(); });

      el.cats.addEventListener("click", (e) => {
        const chip = e.target.closest(".cat-chip");
        if (chip) applyCategory(chip.dataset.cat);
      });

      // A project may route to its own folder.  Choosing one only changes the
      // *default* destination — a folder the user typed or browsed to is never
      // overwritten, and the backend applies the same rule.
      if (el.project) {
        el.project.value = model.projectId;
        model.baseDir = rootFor(model.projectId);
        if (!model.dirTouched) applyCategory(model.category);
        el.project.addEventListener("change", () => {
          model.projectId = el.project.value;
          model.baseDir = rootFor(model.projectId);
          if (!model.dirTouched) applyCategory(model.category);
        });
      }

      dlg.qs("#ndPaste").addEventListener("click", async () => {
        try {
          const text = (await navigator.clipboard.readText() || "").trim();
          if (text) { el.url.value = text.split(/\s/)[0]; probe(); }
        } catch {
          Components.toast(L("toast.clipboard_blocked", "Clipboard blocked"), L("toast.clipboard_blocked_msg", "Allow clipboard access or paste manually"), "warning");
        }
      });

      dlg.qs("#ndBrowse").addEventListener("click", async () => {
        const dir = await API.selectDirectory();
        if (dir) {
          model.baseDir = dir;
          model.dirTouched = false;
          applyCategory(model.category);
        }
      });

      dlg.qs("#ndAdvToggle").addEventListener("click", () => {
        const panel = dlg.qs("#ndAdv");
        panel.hidden = !panel.hidden;
        dlg.qs("#ndAdvToggle").setAttribute("aria-expanded", String(!panel.hidden));
        dlg.qs("#ndAdvToggle").classList.toggle("open", !panel.hidden);
      });

      // The primary button names the action it will actually take.  The
      // "Start immediately" switch is what decides between downloading now and
      // only queueing, so the label follows that switch instead of saying an
      // ambiguous "Download" for both.  A configured start time wins: the
      // download is queued and cannot start early, so the button says so.
      const syncGoLabel = () => {
        const scheduled = !!(model.schedule && model.schedule.start);
        const now = el.autostart.checked && !scheduled;
        const text = L(now ? "dlg.download_now" : "dlg.add_to_queue",
          now ? "Download now" : "Add to queue");
        el.goLabel.textContent = text;
        el.go.setAttribute("data-tip", text);
      };

      // Keep the schedule controls, the Start-immediately switch and the
      // primary button in one consistent state.  A start time disables the
      // switch instead of leaving a contradictory "start now" offer on screen.
      const syncSchedule = () => {
        const parsed = this.validateSchedule(el.start.value, el.end.value);
        model.schedule = parsed;
        el.schedErr.hidden = parsed.ok;
        el.schedErr.textContent = parsed.ok
          ? ""
          : (parsed.error === "same"
            ? L("dlg.schedule_same", "Start and end times must differ")
            : L("dlg.schedule_invalid", "Enter a valid time"));
        const waits = !!parsed.start;
        el.autostart.disabled = waits;
        if (waits) el.autostart.checked = false;
        if (el.startHint) {
          el.startHint.textContent = waits
            ? L("dlg.wait_start", "Queued until the start time")
            : L("dlg.start_off", "Off — add to the queue without starting");
        }
        syncGoLabel();
        updateGo();
      };

      el.autostart.addEventListener("change", syncGoLabel);
      el.start.addEventListener("input", syncSchedule);
      el.end.addEventListener("input", syncSchedule);
      syncSchedule();

      dlg.qs("#ndCancel").addEventListener("click", () => dlg.close());
      el.go.addEventListener("click", async () => {
        const url = (model.normalized || el.url.value).trim();
        const dir = el.dir.value.trim();
        const name = el.name.value.trim();
        const schedule = this.validateSchedule(el.start.value, el.end.value);
        if (!schedule.ok) {
          model.schedule = schedule;
          syncSchedule();
          return;
        }
        el.go.disabled = true;
        el.go.classList.add("busy");
        try {
          const id = await this.resolveConflict(
            app, url, dir, name, el.checksum.value.trim(), el.autostart.checked,
            model.category, model.projectId, schedule, el.shutdown.checked,
            model.size, model.contentType);
          if (id) {
            app.state.highlightId = id;
            dlg.close();
            Components.toast(I18N.t("toast.download_added", "Download added"), name || Utils.fileName({ url }), "success");
            if (el.shutdown.checked) {
              Components.toast(
                I18N.t("queue.shutdown_after_downloads", "Shut down after these downloads"),
                I18N.t("toast.shutdown_on", "The computer will shut down when all downloads finish"),
                "info", 4000);
            }
            if (app.state.page !== "downloads") app.navigate("downloads");
          } else {
            setValid(false, L("dlg.add_error", "Could not add this download"));
          }
        } finally {
          el.go.classList.remove("busy");
          // Restore the *validated* state, not an unconditional enable: after
          // a failed add the button must stay disabled until the URL changes.
          updateGo();
        }
      });

      // Prefill flows.
      if (prefillUrl) {
        el.url.value = prefillUrl;
        probe();
      } else if (paste) {
        try {
          const text = (await navigator.clipboard.readText() || "").trim();
          if (text && /^https?:\/\//i.test(text)) {
            el.url.value = text.split(/\s/)[0];
            probe();
          }
        } catch {}
      }
      el.url.focus();
    } catch (e) {
      Components.toast(I18N.t("toast.open_dialog_failed", "Could not open dialog"), String(e), "error");
      API.logJs("openNewDownload: " + String(e));
    }
  },

  /**
   * Canonical "HH:MM" for a native time input, or "" when not configured.
   *
   * `00:00` is the dialog's "not set" sentinel — never a midnight schedule.
   * Returns null only for genuinely malformed text (native inputs normally
   * cannot produce it, but the value is still validated before submission).
   */
  normalizeScheduleTime(value) {
    const raw = String(value == null ? "" : value).trim();
    if (!raw) return "";
    const match = /^(\d{1,2}):(\d{1,2})$/.exec(raw);
    if (!match) return null;
    const hours = Number(match[1]);
    const minutes = Number(match[2]);
    if (!(hours >= 0 && hours <= 23 && minutes >= 0 && minutes <= 59)) return null;
    const canonical = `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}`;
    return canonical === "00:00" ? "" : canonical;
  },

  /** Validate and canonicalise the optional start/end pair. */
  validateSchedule(start, end) {
    const startTime = this.normalizeScheduleTime(start);
    const endTime = this.normalizeScheduleTime(end);
    if (startTime === null || endTime === null) {
      return { ok: false, error: "invalid", start: "", end: "" };
    }
    if (startTime && endTime && startTime === endTime) {
      return { ok: false, error: "same", start: startTime, end: endTime };
    }
    return { ok: true, error: "", start: startTime, end: endTime };
  },

  /**
   * Decide the Multi-Internet Boost choice for ONE new download.
   *
   * - Automatic Boost enabled -> "auto" with no prompt.
   * - Two eligible connections and automatic Boost off -> ask exactly once
   *   with "Use both connections" / "Download normally".
   * - Anything else (one connection, proxy, unavailable) -> no prompt, normal.
   */
  async _boostModeForNewDownload(app, url) {
    const settings = (app && app.state && app.state.settings) || {};
    if (settings.boost_auto) return "auto";
    if (typeof API.getBoostAvailability !== "function") return "normal";
    let info = null;
    try {
      info = await API.getBoostAvailability(url);
    } catch (e) {
      info = null;
    }
    if (info && info.auto) return "auto";
    if (
      info && info.available && Number(info.connection_count || (info.connections || []).length) >= 2 &&
      typeof Components !== "undefined" && typeof Components.boostPrompt === "function"
    ) {
      const choice = await Components.boostPrompt({
        meteredAvailable: !!info.metered_available,
      });
      return choice === "boost" ? "boost" : "normal";
    }
    return "normal";
  },

  async resolveConflict(app, url, directory, name, checksum, autostart, category, projectId, schedule = {}, shutdownWhenDone = false, size = 0, contentType = "") {
    const policy = (app.state.settings && app.state.settings.duplicate_policy) || "ask";
    // One place that knows the positional shape of `add_download`, so adding a
    // parameter to the bridge never means editing seven call sites again.
    // The Boost prompt is resolved lazily right before the first actual add,
    // so cancelling a duplicate-conflict dialog never asks about Boost.
    let boostMode;
    const ensureBoostMode = async () => {
      if (boostMode === undefined) {
        boostMode = await this._boostModeForNewDownload(app, url);
      }
      return boostMode;
    };
    const add = async (allowDuplicate = false, conflict = "") => {
      const mode = await ensureBoostMode();
      return API.addDownload(url, directory, name, checksum, autostart, category,
        allowDuplicate, conflict, Math.max(0, Math.round(size || 0)), contentType || "", projectId || "",
        schedule.start || "", schedule.end || "", !!shutdownWhenDone, mode);
    };
    let conflict = null;
    try { conflict = await API.checkDuplicate(url, directory, name); } catch (e) {}
    const hasConflict = conflict && (conflict.reason || conflict.has_active);
    if (!hasConflict) return add();
    if (policy === "allow") return add(true);
    if (policy === "replace") return add(false, "replace");
    // "rename" means: create a NEW task with a unique destination name now.
    // It is not the same as "allow", which keeps the original name.
    if (policy === "rename") return add(false, "rename");
    // "ask" — show the conflict dialog.
    const choice = await Components.conflictPrompt({
      reason: conflict.reason || (conflict.has_active ? "same_url" : ""),
      filePath: conflict.file_path, name,
    });
    if (choice === "cancel") return "";
    if (choice === "open_task") {
      app.navigate("downloads");
      app.state.highlightId = conflict.active_task_id;
      app.state.listSig = "";
      app._renderDownloads(true);
      return "";
    }
    if (choice === "open") {
      API.openFileAt(conflict.file_path);
      return "";
    }
    if (choice === "replace") return add(false, "replace");
    if (choice === "again") return add(true);
    if (choice === "rename") return add(false, "rename");
    return add();
  },
};
