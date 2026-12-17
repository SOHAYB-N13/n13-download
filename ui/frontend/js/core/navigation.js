/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Core: Navigation
   ═══════════════════════════════════════════════════════════════════════════

   Page switching: sidebar wiring, active-page classes, entrance animation,
   the nav indicator, page chrome (title/subtitle) and the per-page render
   dispatch.  The per-page render calls remain owned by App (they are feature
   entry points that will be handed to their features in later phases); this
   module only decides *when* they run.

   Extracted verbatim from app.js (Phase 2).  `App.navigate` delegates here.
   ═══════════════════════════════════════════════════════════════════════════ */

/* global Utils, I18N, Queue, Groups, ScheduledPanel */

const Nav = {
  /** Bind sidebar nav items, expandable groups and the collapse toggle. */
  bind(app) {
    Utils.$qa(".nav-item[data-page]:not([data-nav-cat])").forEach((item) => {
      item.addEventListener("click", () => app.navigate(item.dataset.page));
    });
    Utils.$qa(".nav-item[data-nav-cat]").forEach((item) => {
      item.addEventListener("click", () => app.navigate("downloads", { category: item.dataset.navCat }));
    });

    Utils.$qa(".nav-parent[data-nav-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        // Parent headers are hidden in the icon-only rail; ignore any stray
        // activation so the flattened child list cannot collapse invisibly.
        if (document.body.classList.contains("sidebar-collapsed")) return;
        const group = btn.closest(".nav-group");
        if (group) this.setGroupOpen(app, group, !this.isGroupOpen(group));
      });

      btn.addEventListener("keydown", (e) => {
        const group = btn.closest(".nav-group");
        if (!group || document.body.classList.contains("sidebar-collapsed")) return;
        const open = this.isGroupOpen(group);
        if (e.key === "ArrowRight" || e.key === "ArrowDown") {
          e.preventDefault();
          if (!open) this.setGroupOpen(app, group, true);
          if (e.key === "ArrowRight") {
            const first = group.querySelector(".nav-children .nav-item[data-page]");
            if (first) first.focus();
          }
        } else if (e.key === "ArrowLeft" && open) {
          e.preventDefault();
          this.setGroupOpen(app, group, false);
        }
      });
    });

    Utils.$id("sidebarToggle")?.addEventListener("click", () => app.toggleSidebar());

    // The speed monitor is primarily a readout, but it doubles as a shortcut
    // back to the live Downloads workspace.
    const speed = Utils.$id("sideSpeed");
    if (speed) {
      const open = () => { if (app.state.page !== "downloads") app.navigate("downloads"); };
      speed.addEventListener("click", open);
      speed.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); }
      });
    }
  },

  isGroupOpen(group) {
    return !group || group.dataset.open !== "false";
  },

  setGroupOpen(app, group, open) {
    if (!group) return;
    const changed = this.isGroupOpen(group) !== open;
    group.dataset.open = String(open);
    const btn = group.querySelector(".nav-parent");
    const collapsed = document.body.classList.contains("sidebar-collapsed");
    if (btn) btn.setAttribute("aria-expanded", String(open && !collapsed));
    this.moveNavIndicator(app);
    if (changed) this.settleIndicator(app, group);
  },

  /** Keep the indicator in step while the group height animates. */
  settleIndicator(app, group) {
    const children = group?.querySelector(".nav-children");
    if (!children) return;
    const done = () => this.moveNavIndicator(app);
    children.addEventListener("transitionend", (e) => {
      if (e.propertyName === "grid-template-rows") done();
    }, { once: true });
    // No transitionend is emitted when the transition is skipped entirely.
    setTimeout(done, 380);
  },

  toggleSidebar(app) {
    app.state.sidebarCollapsed = !app.state.sidebarCollapsed;
    this.applySidebar(app);
    Prefs.save(app);
  },

  applySidebar(app) {
    const collapsed = app.state.sidebarCollapsed;
    document.body.classList.toggle("sidebar-collapsed", collapsed);
    // The parent rows are the only visible items in the rail, so they report
    // their real (hidden) child state only when the sidebar is expanded.
    Utils.$qa(".nav-parent").forEach((btn) => {
      const group = btn.closest(".nav-group");
      btn.setAttribute("aria-expanded", String(this.isGroupOpen(group) && !collapsed));
    });
    // The indicator is positioned from offsetTop/offsetHeight, both of which
    // change with the sidebar width. Reposition after the new layout applies.
    requestAnimationFrame(() => this.moveNavIndicator(app));
  },

  /**
   * Paint the active sidebar destination.  Download categories share
   * data-page="downloads" and are distinguished by data-nav-cat, so the
   * normal page comparison alone cannot tell which one is current.
   */
  syncActive(app) {
    const page = app.state.page;
    const cat = app.state.catFilter || "all";
    let activeNav = null;
    Utils.$qa(".nav-item[data-page]").forEach((n) => {
      const navCat = n.dataset ? n.dataset.navCat : "";
      const on = navCat
        ? (page === "downloads" && navCat === cat)
        : n.dataset.page === page;
      n.classList.toggle("active", on);
      if (on) {
        n.setAttribute("aria-current", "page");
        activeNav = n;
      } else {
        n.removeAttribute("aria-current");
      }
    });
    const group = activeNav?.closest(".nav-group") || null;
    Utils.$qa(".nav-group").forEach((g) => g.classList.toggle("has-active", g === group));
    this.moveNavIndicator(app);
    return group;
  },

  navigate(app, page, options = {}) {
    if (!app.pages[page]) return;
    if (page === "downloads") {
      const nextCat = (options && options.category) || "all";
      if (app.state.catFilter !== nextCat) {
        app.state.catFilter = nextCat;
        app.state.listSig = "";
        if (typeof app._clearSelection === "function") app._clearSelection();
      }
    }
    app.state.page = page;
    document.body.dataset.page = page;
    Utils.$qa(".page").forEach((p) => p.classList.remove("active"));
    const target = Utils.$id("page-" + page);
    if (target) {
      target.classList.add("active");
      // Re-trigger the entrance animation.
      target.classList.remove("page-enter");
      void target.offsetWidth;
      target.classList.add("page-enter");
    }
    // Navigating to a child always reveals its group, even if it was collapsed
    // manually earlier in the session.
    const group = this.syncActive(app);
    if (group && !this.isGroupOpen(group)) this.setGroupOpen(app, group, true);

    this.renderPageChrome(app);
    if (group) this.settleIndicator(app, group);

    if (page === "history") app._renderHistory();
    if (page === "settings") app._buildSettings();
    if (page === "browser") app._refreshServerStatus();
    if (page === "logs") app._renderLogs();
    if (page === "dashboard") app._renderDashboardLists();
    if (page === "downloads") {
      // The group strip lives inside this page, so it repaints with it — the
      // workspace never shows a stale tab row.
      if (typeof Groups !== "undefined") Groups.paint();
      if (typeof ScheduledPanel !== "undefined") ScheduledPanel.render(app);
      app._renderDownloads(true);
    }
    // The Queue page owns its own rendering (js/features/queue/queue.js).
    if (page === "queue" && typeof Queue !== "undefined") Queue.render();
    // The group selector on the Batch page fills from the shared project list;
    // refresh it on entry so it is never stale after a group change elsewhere.
    if (page === "batch") app._syncProjectSelects();
  },

  moveNavIndicator(app) {
    const active = Utils.$q(".nav-item[data-page].active");
    const ind = Utils.$id("navIndicator");
    if (!active || !ind) return;
    // When the active page sits inside a collapsed group, anchor the
    // indicator to the visible parent row.  The collapsed rail flattens the
    // hierarchy and keeps every child row visible, so there it stays on the
    // page itself.
    const group = active.closest(".nav-group");
    const collapsed = document.body.classList.contains("sidebar-collapsed");
    const anchor = group && !collapsed && !this.isGroupOpen(group)
      ? group.querySelector(".nav-parent") || active
      : active;
    ind.style.transform = `translateY(${anchor.offsetTop}px)`;
    ind.style.height = anchor.offsetHeight + "px";
  },

  renderPageChrome(app) {
    const meta = app.pages[app.state.page];
    const key = "page." + app.state.page;
    const subKey = key + ".sub";
    const title = I18N.t(key, meta.title);
    const titleEl = Utils.$id("pageTitle");
    // Keep the i18n key in step with the open page: `I18N.apply()` runs again
    // after language/settings load and would otherwise rewrite this dynamic
    // heading with the static `page.dashboard` key baked into index.html.
    titleEl.dataset.i18n = key;
    titleEl.textContent = title;

    // Downloads is a dense workspace, so its header drops the redundant
    // subtitle and uses tighter spacing.  Every other page keeps the shared
    // header untouched.
    const compact = app.state.page === "downloads";
    const sub = Utils.$id("pageSub");
    sub.dataset.i18n = subKey;
    sub.textContent = I18N.t(subKey, meta.sub);
    sub.hidden = compact;
    const head = Utils.$q(".page-head");
    if (head) {
      head.classList.toggle("is-compact", compact);
      // Batch is a focused form rather than a dashboard, so it keeps its
      // subtitle but uses the tighter header spacing.
      head.classList.toggle("is-batch", app.state.page === "batch");
    }

    document.title = `${title} · N13 Download Manager`;
  },
};
