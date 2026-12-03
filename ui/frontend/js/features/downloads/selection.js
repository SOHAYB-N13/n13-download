/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Downloads selection and bulk actions
   ═══════════════════════════════════════════════════════════════════════════

   Owns Explorer-style row selection, the contextual bulk bar, select-all and
   the bulk action dispatch.  Row task filtering/rendering stays in
   DownloadsView; this module only interprets the current selection.
   ═══════════════════════════════════════════════════════════════════════════ */

/* global Utils, I18N, API, Components, DownloadsView */

const DownloadsSelection = {
  selectedTasks(app) {
    const sel = app.state.selectedIds;
    if (!sel || !sel.size) return [];
    const order = Array.from(Utils.$qa("#downloadList .dl-row")).map((r) => r.dataset.id);
    const ids = order.filter((id) => sel.has(id));
    const rest = Array.from(sel).filter((id) => !order.includes(id));
    return [...ids, ...rest].map((id) => app.state.downloads[id]).filter(Boolean);
  },

  onRowSelect(app, id, e) {
    const sel = app.state.selectedIds;
    const ctrl = !!(e && (e.ctrlKey || e.metaKey));
    const shift = !!(e && e.shiftKey);

    // Current visual order of the rendered list (range selection follows it).
    const order = Array.from(Utils.$qa("#downloadList .dl-row")).map((r) => r.dataset.id);
    const clicked = order.indexOf(id);

    if (shift && app.state.selAnchor != null && clicked !== -1) {
      const a = order.indexOf(app.state.selAnchor);
      if (a !== -1) {
        const [lo, hi] = a <= clicked ? [a, clicked] : [clicked, a];
        const range = new Set(order.slice(lo, hi + 1));
        if (ctrl) {
          // Ctrl+Shift: add the range to the current selection (no duplicates).
          range.forEach((x) => sel.add(x));
        } else {
          // Shift: replace the selection with the range.
          sel.clear();
          range.forEach((x) => sel.add(x));
        }
        // Anchor stays the same across Shift ranges.
      } else {
        sel.clear(); sel.add(id);
        app.state.selAnchor = id;
      }
    } else if (ctrl) {
      // Ctrl+Click: toggle the item, keep the rest of the selection.
      if (sel.has(id)) sel.delete(id); else sel.add(id);
      app.state.selAnchor = id;
    } else {
      // Normal click: clear previous selection, select only this item.
      sel.clear(); sel.add(id);
      app.state.selAnchor = id;
    }
    if (!sel.size) app.state.selAnchor = null;
    app._syncSelection();
  },

  syncSelection(app) {
    const sel = app.state.selectedIds;
    const visible = new Set();
    Utils.$qa("#downloadList .dl-row").forEach((row) => {
      const id = row.dataset.id;
      visible.add(id);
      const on = sel.has(id);
      row.classList.toggle("sel", on);
      if (on) row.setAttribute("aria-selected", "true");
      else row.removeAttribute("aria-selected");
      const box = row.querySelector(".dl-check");
      if (box) box.setAttribute("aria-checked", String(on));
    });
    // Drop stale ids / anchor that are no longer in the current view.
    let pruned = false;
    sel.forEach((id) => { if (!visible.has(id)) { sel.delete(id); pruned = true; } });
    if (pruned && !sel.size) app.state.selAnchor = null;
    if (app.state.selAnchor != null && !visible.has(app.state.selAnchor)) app.state.selAnchor = null;
    app._renderSelBar();
    this.syncBulkBar(app);
  },

  clearSelection(app) {
    app.state.selectedIds.clear();
    app.state.selAnchor = null;
    this.syncSelection(app);
  },

  /** Keep the persistent bulk-action bar in step with selection + row states. */
  syncBulkBar(app) {
    const sel = this.selectedTasks(app);
    const hasState = (states) => sel.some((t) => states.includes(t.state));
    const bar = Utils.$id("dlBulkBar");
    if (bar) bar.hidden = sel.length === 0;
    const count = Utils.$id("dlBulkCount");
    if (count) count.textContent = sel.length;
    const setDisabled = (id, off) => {
      const el = Utils.$id(id);
      if (el) el.disabled = !!off;
    };
    const ACTIVE = ["Downloading", "Analyzing", "Starting", "Merging", "Verifying"];
    setDisabled("dlBulkResume", !hasState(["Paused"]));
    setDisabled("dlBulkPause", !hasState(["Downloading"]));
    setDisabled("dlBulkCancel", !hasState([...ACTIVE, "Paused", "Queued"]));
    setDisabled("dlBulkRemove", sel.length === 0);

    const all = DownloadsView.groupTasks(app);
    setDisabled("dlBulkClearCompleted", !all.some((t) => t.state === "Complete"));
    setDisabled("dlBulkClearFailed", !all.some((t) => ["Failed", "Cancelled", "Stopped"].includes(t.state)));

    const box = Utils.$id("dlSelectAll");
    if (box) {
      const visible = DownloadsView.filteredTasks(app).map((t) => t.id);
      const picked = visible.filter((id) => app.state.selectedIds.has(id)).length;
      box.disabled = visible.length === 0;
      box.checked = visible.length > 0 && picked === visible.length;
      box.indeterminate = picked > 0 && picked < visible.length;
    }
  },

  bulkSelectAll(app, on) {
    const visible = DownloadsView.filteredTasks(app).map((t) => t.id);
    if (on) visible.forEach((id) => app.state.selectedIds.add(id));
    else visible.forEach((id) => app.state.selectedIds.delete(id));
    app.state.selAnchor = on ? (visible[0] || null) : null;
    app._syncSelection();
  },

  bulkRun(app, kind) {
    const sel = this.selectedTasks(app);
    if (!sel.length) return;
    const ids = (states) => sel.filter((t) => states.includes(t.state)).map((t) => t.id);
    const ACTIVE = ["Downloading", "Analyzing", "Starting", "Merging", "Verifying"];
    if (kind === "resume") app.rowCallbacks.onResume(ids(["Paused"]));
    else if (kind === "pause") app.rowCallbacks.onPause(ids(["Downloading"]));
    else if (kind === "cancel") app.rowCallbacks.onCancel(ids([...ACTIVE, "Paused", "Queued"]));
    else if (kind === "remove") app.rowCallbacks.onRemove(sel.map((t) => t.id));
  },

  bulkClear(app, kind) {
    const states = kind === "completed"
      ? ["Complete"]
      : ["Failed", "Cancelled", "Stopped"];
    const ids = DownloadsView.groupTasks(app).filter((t) => states.includes(t.state)).map((t) => t.id);
    if (ids.length) app.rowCallbacks.onRemove(ids);
  },

  /**
   * Rebuild the docked action bar for the current selection.
   *
   * Only actions valid for the selected states are rendered, so the bar stays
   * short and never shows a button that cannot do anything.
   */
  renderSelBar(app) {
    const bar = Utils.$id("selBar");
    if (!bar) return;
    const tasks = this.selectedTasks(app);

    if (!tasks.length) {
      bar.hidden = true;
      return;
    }
    bar.hidden = false;

    const n = tasks.length;
    const countEl = Utils.$id("sbCount");
    if (countEl) countEl.textContent = n;
    const lblEl = Utils.$id("sbCountLabel");
    if (lblEl) {
      lblEl.textContent = n > 1
        ? I18N.t("sel.selected_plural", "selected")
        : I18N.t("sel.selected", "selected");
    }

    const actions = Components.selectionActions(tasks, app.rowCallbacks);
    const host = Utils.$id("sbActions");
    if (!host) return;

    host.innerHTML = actions.map((a) => {
      if (a.separator) return '<span class="sb-divider" aria-hidden="true"></span>';
      const cls = a.kind === "primary" ? " primary" : (a.kind === "danger" ? " danger" : "");
      // `data-tip` directly, never `data-i18n-tip`: that attribute is resolved
      // as a *dictionary key* on every language change, so handing it an
      // already-translated label made the lookup miss and blanked the tooltip.
      // The label is also the button's visible text, so repeating it in a
      // tooltip adds nothing — the tooltip is dropped on purpose.
      return `<button class="sb-btn${cls}" data-sb="${a.id}">${Utils.icon(a.icon, 15)}<span>${Utils.escapeHtml(a.label)}</span></button>`;
    }).join("");

    // Wire fresh handlers each render (the list is short and changes with state).
    Utils.$qa("[data-sb]", host).forEach((btn) => {
      const id = btn.dataset.sb;
      const a = actions.find((x) => x.id === id);
      if (!a || !a.run) return;
      btn.addEventListener("click", () => a.run());
    });
  },

  // ── Context-menu action targeting (Windows File Explorer rule) ──────
  //
  // If the right-clicked task is part of the current multi-selection, the
  // action applies to the WHOLE selection.  Otherwise it applies only to the
  // right-clicked task.  This keeps `selectedIds` (selection) and `contextId`
  // (right-clicked task) as separate concepts.

  actionTargetIds(app, contextId) {
    const sel = app.state.selectedIds;
    if (contextId && sel.has(contextId) && sel.size > 1) return Array.from(sel);
    return contextId ? [contextId] : [];
  },

  asIds(app, x) {
    return Array.isArray(x) ? x : [x];
  },

  // Run a single-task async action over every id, never letting one failure
  // stop the rest.
  async forEachId(app, ids, fn) {
    for (const id of ids) {
      try { await fn(id); } catch (e) { API.logJs("batch action: " + String(e)); }
    }
  },
};
