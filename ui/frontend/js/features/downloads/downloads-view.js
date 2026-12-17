/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Feature: Downloads (view: filtering, rendering,
   selection, action bar, queue strip)
   ═══════════════════════════════════════════════════════════════════════════

   Everything the Downloads page renders or derives from task state:
   filtered/sorted task list, list rendering with signature-based diffing,
   category strip, selection (Windows File Explorer style), the docked
   selection action bar, the queue strip and row add/update/remove.

   Extracted verbatim from app.js (Phase 4).  Functions receive the
   orchestrating `App` object; `App._*` delegates keep the original surface.
   ═══════════════════════════════════════════════════════════════════════════ */

/* global Utils, API, I18N, Components */

const DownloadsView = {
  /**
   * Canonical category order — the backend's own vocabulary.
   *
   * These are exactly the values `core/analyzer.detect_category` can return, so
   * every category a task can actually carry has a place in this order.  A name
   * that is not listed here still renders (it is appended, sorted) — that is how
   * a legacy task stored under an older name keeps working.
   */
  // Display order for the category navigation.  Kept as a literal (rather
  // than read from `Utils.CATEGORY_ORDER`) so this module still loads on its
  // own in tests; `tests/frontend/category-parity.test.mjs` asserts the two
  // lists - and the backend's extension table - all agree, so the copy cannot
  // drift.
  CAT_ORDER: ["Images", "Videos", "Audio", "Documents", "Archives", "Other"],

  taskArray(app) { return Object.values(app.state.downloads); },

  /**
   * The navigation category a task belongs to.  Legacy rows ("Music",
   * "Programs", "General") are mapped for display/filtering only; the stored
   * category and the task's original directory are untouched.
   */
  taskCategory(task) {
    const raw = (task && task.category) || "Other";
    if (typeof Utils !== "undefined" && typeof Utils.navCategory === "function") {
      return Utils.navCategory(raw);
    }
    if (raw === "Music") return "Audio";
    if (raw === "Programs" || raw === "General") return "Other";
    return this.CAT_ORDER.includes(raw) ? raw : "Other";
  },

  /**
   * Hide chrome that only operates on list rows while the app-wide list is
   * genuinely empty.
   *
   * This is deliberately based on the *whole* download set, never on the open
   * group or the active filter/search.  A filter that hides every row while
   * downloads still exist must keep its own controls visible, otherwise the
   * user cannot undo the filter.  The stats strip is part of the same rule:
   * with no downloads there is nothing for it to count, but its settings stay
   * reachable from Settings.
   */
  syncEmptyChrome(app) {
    const empty = this.taskArray(app).length === 0;
    const page = Utils.$id("page-downloads");
    if (page) page.classList.toggle("is-empty", empty);
    const toolbar = Utils.$q("#page-downloads .dl-filters");
    if (toolbar) toolbar.hidden = empty;
    const strip = Utils.$id("queueStrip");
    if (strip) strip.hidden = empty;
  },

  /**
   * The tasks in the open group, before any filter or search is applied.
   *
   * This is the base list for everything that *describes* what the user is
   * looking at — the filter chips, the category strip and the list itself — so
   * those counts always agree with the rows.  The queue strip deliberately does
   * not use it: the queue is one app-wide thing, not a per-group one.
   *
   * `GroupsModel` is guarded because this module also loads in unit tests that
   * do not pull the group feature in.
   */
  groupTasks(app) {
    const all = this.taskArray(app);
    const group = app.state.activeProject;
    if (typeof GroupsModel !== "undefined" && !GroupsModel.isAll(group)) {
      return GroupsModel.tasksFor(all, group);
    }
    return all;
  },

  filteredTasks(app) {
    const { filter, search, sortKey, sortDir } = app.state;
    // Group scope comes first, so every filter below — the chips, the category
    // strip, the search and the counts — describes the group the user is
    // looking at rather than the whole workspace.
    let list = this.groupTasks(app);

    if (filter !== "all") {
      const map = {
        active: ["Downloading", "Analyzing", "Starting", "Merging", "Verifying", "Stopping"],
        queued: ["Queued"],
        paused: ["Paused"],
        completed: ["Complete"],
        failed: ["Failed", "Cancelled", "Stopped"],
      };
      const states = map[filter] || [];
      list = list.filter((t) => states.includes(t.state));
    }

    if (search) {
      list = list.filter((t) =>
        Utils.fileName(t).toLowerCase().includes(search) ||
        (t.url || "").toLowerCase().includes(search) ||
        Utils.hostOf(t.url).includes(search));
    }

    // Category view.  Legacy categories map onto the current navigation
    // vocabulary; unknown/empty values are part of Other.
    if (app.state.catFilter !== "all") {
      list = list.filter((t) => this.taskCategory(t) === app.state.catFilter);
    }

    const key = {
      newest: (t) => t.created_at || 0,
      name: (t) => Utils.fileName(t).toLowerCase(),
      size: (t) => t.total || 0,
      progress: (t) => (t.total > 0 ? t.completed / t.total : 0),
      speed: (t) => t.speed_bps || 0,
      status: (t) => t.state,
      // Effective start order first — what the scheduler will really do — with
      // the manual position as a tiebreak for everything that is not waiting.
      // Sorting by `queue_index` alone was the lie: once priorities differ it
      // is not the order anything starts in.  See docs/QUEUE.md §2.
      queue: (t) => [
        t.queue_position > 0 ? t.queue_position : Number.MAX_SAFE_INTEGER,
        t.queue_index >= 0 ? t.queue_index : Number.MAX_SAFE_INTEGER,
      ],
    }[sortKey] || ((t) => t.created_at || 0);

    list = [...list].sort((a, b) => this.compareKeys(key(a), key(b)) * sortDir);
    return list;
  },

  /**
   * Compare two sort keys, which may be scalars or tuples.
   *
   * Tuple keys compare element by element so a secondary key can break a tie
   * without collapsing into a string comparison (`[10, 0] < [9, 0]` would be
   * true as strings and wrong as numbers).
   */
  compareKeys(a, b) {
    const aa = Array.isArray(a) ? a : [a];
    const bb = Array.isArray(b) ? b : [b];
    const n = Math.max(aa.length, bb.length);
    for (let i = 0; i < n; i++) {
      const x = aa[i];
      const y = bb[i];
      if (x < y) return -1;
      if (x > y) return 1;
    }
    return 0;
  },

  renderDownloads(app, structureChanged = false) {
    if (app.state.page !== "downloads" && !structureChanged) return;
    this.syncEmptyChrome(app);
    const listEl = Utils.$id("downloadList");
    const headEl = Utils.$id("downloadHead");
    const emptyEl = Utils.$id("downloadsEmpty");
    const tasks = this.filteredTasks(app);
    // `activeProject` is part of the signature: two different groups can hold
    // the same set of ids only if a task moved, and switching groups must
    // always rebuild the rows rather than diff against the previous group's.
    const sig = tasks.map((t) => t.id).join("|")
      + "::" + app.state.filter + app.state.sortKey + app.state.sortDir
      + app.state.search + "::" + app.state.catFilter
      + "::" + (app.state.activeProject || "");

    if (sig === app.state.listSig && !structureChanged) {
      tasks.forEach((t) => app._updateRow(t));
      // Task states may have changed, which changes the available actions.
      if (app.state.selectedIds.size) app._renderSelBar();
      return;
    }
    app.state.listSig = sig;
    // The tab row shows a live count per group and a state dot, so it is
    // repainted with the list rather than only when a group itself changes.
    if (typeof Groups !== "undefined") Groups.paint();
    // The chips are group-scoped, so switching groups has to renumber them.
    // (Task *state* changes go through the event path, which calls this too.)
    this.updateCounts(app);

    if (!this.taskArray(app).length) {
      headEl.hidden = true;
      listEl.innerHTML = "";
      app._clearSelection();
      // Nothing anywhere yet.  The command bar already offers New download,
      // Paste URL and Add batch, and the group strip has the group "+", so the
      // centered empty state is not allowed to repeat them.  Import Downloads
      // is the one path that exists only here.
      //
      // `(key, vars, fallback)` is the same translator shape `I18N.fmt` has;
      // the group view layer is guarded because this module also loads in unit
      // tests that do not pull the group feature in.
      const t = (key, vars, fallback) => I18N.fmt(key, vars, fallback);
      const importBatch = () => app.navigate("batch");
      const opts = (typeof GroupsView !== "undefined")
        ? GroupsView.emptyAllOptions(t, { importBatch })
        : {
            icon: "download",
            title: I18N.t("empty.no_downloads", "No downloads yet"),
            desc: I18N.t("empty.no_downloads_desc", "Paste a link or drop it anywhere to start your first download."),
            actions: [{
              label: I18N.t("empty.import", "Import Downloads"),
              icon: "batch",
              onClick: importBatch,
            }],
          };
      emptyEl.replaceChildren(Components.emptyState(opts));
      emptyEl.hidden = false;
      return;
    }

    if (!tasks.length) {
      headEl.hidden = true;
      listEl.innerHTML = "";
      app._clearSelection();
      const project = (typeof Groups !== "undefined") ? Groups.current() : null;
      // A group being *open* is not the same as the group being *empty*: with
      // a search or a filter active, a group full of downloads can produce an
      // empty row list.  Only the second case may claim "nothing in this
      // group yet"; the first is an ordinary "nothing matches".
      const groupEmpty = !!project && this.groupTasks(app).length === 0;
      const reason = this.emptyReason(app.state);
      const t = (key, vars, fallback) => I18N.fmt(key, vars, fallback);

      if (groupEmpty) {
        // The open group simply has nothing in it yet — a different situation
        // from "your filters hid everything", and it gets a different answer.
        emptyEl.replaceChildren(Components.emptyState(GroupsView.emptyGroupOptions(
          t,
          () => app.openNewDownload(),
        )));
      } else {
        // "Nothing matches" must always come with the way out.  Whatever is
        // hiding the rows — the status chip, the category chip or the search
        // box — the one action offered is the one that undoes *all* of them,
        // so a user can never be left staring at an empty list with no exit.
        emptyEl.replaceChildren(Components.emptyState({
          icon: "search",
          title: I18N.t("empty.nothing_matches", "Nothing matches"),
          desc: reason.categoryOnly
            ? I18N.t("empty.nothing_in_category", "No downloads in this category yet.")
            : I18N.t("empty.nothing_matches_desc", "Try a different filter or search term."),
          actions: reason.resettable
            ? [{
              label: reason.categoryOnly
                ? I18N.t("cat.show_all", "Show all categories")
                : I18N.t("empty.show_all", "Show all downloads"),
              icon: "list",
              primary: true,
              onClick: () => this.resetListFilters(app),
            }]
            : undefined,
        }));
      }
      emptyEl.hidden = false;
      return;
    }

    emptyEl.hidden = true;
    headEl.hidden = false;
    const frag = document.createDocumentFragment();
    tasks.forEach((t) => frag.appendChild(Components.renderRow(t, app.rowCallbacks, app._elapsedFor(t))));
    listEl.replaceChildren(frag);
    app._syncSelection();

    if (app.state.highlightId) {
      const row = listEl.querySelector(`[data-id="${app.state.highlightId}"]`);
      if (row) {
        row.classList.add("flash");
        row.scrollIntoView({ block: "nearest", behavior: "smooth" });
      }
      app.state.highlightId = null;
    }
  },

  /**
   * Render the category filter strip above the list.
   *
   * Hidden unless the list actually spans more than one category: with a
   * single category (or none) the strip is pure noise and just eats a row.
   */
  renderCatStrip(app) {
    const strip = Utils.$id("catStrip");
    if (!strip) return;

    const all = this.groupTasks(app);
    const counts = new Map();
    all.forEach((t) => {
      const c = this.taskCategory(t);
      counts.set(c, (counts.get(c) || 0) + 1);
    });

    if (counts.size < 2) {
      strip.hidden = true;
      strip.innerHTML = "";
      // A filter pointing at a category that no longer exists would hide
      // every row with no way back — drop it.
      if (app.state.catFilter !== "all" && !counts.has(app.state.catFilter)) {
        app.state.catFilter = "all";
      }
      return;
    }

    const ordered = [
      ...this.CAT_ORDER.filter((c) => counts.has(c)),
      ...Array.from(counts.keys()).filter((c) => !this.CAT_ORDER.includes(c)).sort(),
    ];

    const chip = (key, label, n) => {
      const active = app.state.catFilter === key;
      // A toggle button, not a tab: the strip re-filters one list rather than
      // switching between panels, so `aria-pressed` states the truth.
      return `<button class="cat-chip${active ? " active" : ""}" data-cat="${Utils.escapeHtml(key)}" aria-pressed="${active}">`
        + `<span class="cat-t">${Utils.escapeHtml(label)}</span><span class="cat-n">${n}</span></button>`;
    };

    const label = (c) => (typeof Utils !== "undefined" && typeof Utils.categoryLabel === "function")
      ? Utils.categoryLabel(c)
      : I18N.t("category." + c, c);
    strip.innerHTML =
      chip("all", I18N.t("cat.all", "All categories"), all.length) +
      ordered.map((c) => chip(c, label(c), counts.get(c))).join("");
    strip.hidden = false;

    Utils.$qa(".cat-chip", strip).forEach((el) => {
      el.addEventListener("click", () => app._setCatFilter(el.dataset.cat));
    });
  },

  setCatFilter(app, cat) {
    app.state.catFilter = cat || "all";
    app.state.listSig = "";
    if (typeof app._clearSelection === "function") app._clearSelection();
    if (typeof Nav !== "undefined" && typeof Nav.syncActive === "function") Nav.syncActive(app);
    app._renderDownloads(true);
  },

  /**
   * Why the visible list is empty, and whether a filter is responsible.
   *
   * Pure, so the "is the user stuck?" question is testable without a DOM.  The
   * view uses it for two decisions: which wording to show, and — the part that
   * matters — whether the empty state must offer a way back.  An empty list
   * with no exit is the failure this exists to prevent.
   */
  emptyReason(state) {
    const s = state || {};
    const filter = s.filter || "all";
    const catFilter = s.catFilter || "all";
    const search = String(s.search || "").trim();
    const byFilter = filter !== "all";
    const byCategory = catFilter !== "all";
    const bySearch = search.length > 0;
    return {
      filter,
      catFilter,
      search,
      byFilter,
      byCategory,
      bySearch,
      // Only the category chip is hiding things — the app already had precise
      // wording for that case, so keep it.
      categoryOnly: byCategory && !byFilter && !bySearch,
      resettable: byFilter || byCategory || bySearch,
    };
  },

  /**
   * Undo every filter that can hide a row, and put the controls back in sync.
   *
   * Clearing the state alone would leave the status chip and the search box
   * still looking active, so the widgets are reset too — otherwise the toolbar
   * and the list would disagree about what is being shown.
   */
  resetListFilters(app) {
    app.state.filter = "all";
    app.state.catFilter = "all";
    app.state.search = "";
    Utils.syncChipGroup("#filterChips .chip", Utils.$q('#filterChips [data-filter="all"]'));
    const search = Utils.$id("globalSearch");
    if (search) search.value = "";
    if (typeof app._clearSelection === "function") app._clearSelection();
    if (typeof Nav !== "undefined" && typeof Nav.syncActive === "function") Nav.syncActive(app);
    app.state.listSig = "";
    app._renderDownloads(true);
  },

  addRow(app) {
    // New task arrived — refresh structure cheaply.
    app.state.listSig = "";
    app._renderDownloads();
  },

  /**
   * Active-time accumulator for the unified progress component.
   *
   * Elapsed counts only genuinely active phases (Downloading/Starting/
   * Analyzing/Merging/Verifying).  Pausing freezes the value, Resuming
   * continues from the same point, and terminal states (Complete/Failed/
   * Cancelled) freeze it permanently.  Uses state-transition timestamps, so
   * timer jitter never inflates the count.
   */
  elapsedFor(app, task) {
    const id = task.id;
    let e = app.state.elapsed[id];
    const active = ["Downloading", "Starting", "Analyzing", "Merging", "Verifying"].includes(task.state);
    if (!e) {
      e = { ms: 0, from: null };
      // Seed from the backend wall-clock start when we first observe an
      // already-active task (e.g. the app restarted mid-download).
      if (task.started_at) {
        const seed = Math.max(0, (Date.now() / 1000 - task.started_at) * 1000);
        if (seed > 0) e.ms = seed;
      }
      app.state.elapsed[id] = e;
    }
    if (active) {
      if (e.from === null) e.from = Date.now();
    } else if (e.from !== null) {
      e.ms += Date.now() - e.from;
      e.from = null;
    }
    return e.ms + (e.from !== null ? Date.now() - e.from : 0);
  },

  updateRow(app, task) {
    // A row is updated whenever it exists, whatever page is on screen.  The
    // list is rendered into the document even while its section is hidden, so
    // gating this on `state.page` did not avoid work — it dropped every state
    // and progress update for the visible list whenever `state.page` and the
    // active section disagreed, which left rows frozen on a stale label (see
    // `App._initialPage`).
    const row = Utils.$q(`#downloadList [data-id="${task.id}"]`);
    if (row) Components.updateRow(row, task, app._elapsedFor(task));
  },

  removeRow(app, id) {
    app.state.listSig = "";
    const row = Utils.$q(`#downloadList [data-id="${id}"]`);
    if (row) {
      row.classList.add("row-leave");
      setTimeout(() => app._renderDownloads(true), 180);
    } else {
      app._renderDownloads(true);
    }
  },

  async loadDownloads(app) {
    const downloads = await API.getDownloads();
    if (!downloads) return;
    app.state.downloads = {};
    downloads.forEach((t) => { app.state.downloads[t.id] = t; });
    app.state.listSig = "";
    app._renderDownloads(true);
    app._updateBadge();
    app._updateCounts();
  },

  updateBadge(app) {
    this.updateCategoryBadges(app);
  },

  /** Paint the file count on every sidebar category destination. */
  updateCategoryBadges(app, tasks) {
    const all = tasks || this.groupTasks(app);
    const counts = { all: all.length };
    for (const cat of this.CAT_ORDER) counts[cat] = 0;
    for (const t of all) {
      const c = this.taskCategory(t);
      if (Object.prototype.hasOwnProperty.call(counts, c)) counts[c] += 1;
    }
    const nodes = (typeof Utils !== "undefined" && Utils.$qa) ? Utils.$qa("[data-cat-count]") : [];
    nodes.forEach((el) => {
      const n = counts[el.dataset.catCount] || 0;
      el.textContent = String(n);
      el.hidden = n === 0;
    });
    const badge = Utils.$id ? Utils.$id("navBadge") : null;
    if (badge) {
      const n = counts.all;
      badge.textContent = String(n);
      badge.hidden = n === 0;
    }
  },

  updateCounts(app) {
    // Category- and group-scoped, so the summary cards and filter counts
    // always describe the rows the active category can show.
    const groupAll = this.groupTasks(app);
    const cat = app.state.catFilter || "all";
    const all = cat === "all"
      ? groupAll
      : groupAll.filter((t) => this.taskCategory(t) === cat);
    this.updateCategoryBadges(app, groupAll);
    const count = (states) => all.filter((t) => states.includes(t.state)).length;
    const set = (f, v) => { const el = Utils.$q(`#filterChips [data-filter="${f}"] .chip-n`); if (el) el.textContent = v; };
    const counts = {
      all: all.length,
      active: count(["Downloading", "Analyzing", "Starting", "Merging", "Verifying", "Stopping"]),
      queued: count(["Queued"]),
      paused: count(["Paused"]),
      completed: count(["Complete"]),
      failed: count(["Failed", "Cancelled", "Stopped"]),
    };
    Object.entries(counts).forEach(([f, v]) => set(f, v));

    // Summary cards read the same numbers as the filter chips.
    const sum = (id, v) => { const el = Utils.$id(id); if (el) el.textContent = v; };
    sum("dlSumActive", counts.active);
    sum("dlSumCompleted", counts.completed);
    sum("dlSumPaused", counts.paused);
    sum("dlSumFailed", counts.failed);
    const meter = (id, v) => {
      const el = Utils.$id(id);
      if (el) el.style.width = (v ? Math.max(6, Math.round((v / Math.max(all.length, 1)) * 100)) : 0) + "%";
    };
    meter("dlSumActiveBar", counts.active);
    meter("dlSumCompletedBar", counts.completed);
    meter("dlSumPausedBar", counts.paused);
    meter("dlSumFailedBar", counts.failed);
    const by = (states) => all.filter((t) => states.includes(t.state));
    const bars = (id, list) => {
      const host = Utils.$id(id);
      if (!host) return;
      host.innerHTML = list.slice(0, 8).map((t) => {
        const pct = t.total > 0 ? Math.round((t.completed / t.total) * 100) : 0;
        return `<i style="height:${Math.max(8, Math.min(100, pct))}%"></i>`;
      }).join("");
    };
    bars("dlSumActiveBars", by(["Downloading", "Analyzing", "Starting", "Merging", "Verifying", "Stopping"]));
    bars("dlSumCompletedBars", by(["Complete"]));
    bars("dlSumPausedBars", by(["Paused"]));
    bars("dlSumFailedBars", by(["Failed", "Cancelled", "Stopped"]));
    Utils.$qa("#dlSummary [data-sum-filter]").forEach((btn) => {
      const on = btn.dataset.sumFilter === app.state.filter;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-pressed", String(on));
    });
    const stateSel = Utils.$id("stateFilterSelect");
    if (stateSel && stateSel.value !== app.state.filter) stateSel.value = app.state.filter;

    app._renderQueueStrip();
    if (typeof DownloadsSelection !== "undefined") DownloadsSelection.syncBulkBar(app);
    if (typeof app._renderStatusBar === "function") app._renderStatusBar();
  },

  showSkeletons(app) {
    Utils.$id("downloadList").innerHTML = Components.skeletonRows(4);
    const body = Utils.$q("#dashActive .panel-body");
    if (body) body.innerHTML = Components.skeletonRows(2);
  },
};
