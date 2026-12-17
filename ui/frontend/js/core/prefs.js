/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Core: Preferences (theme / sidebar)
   ═══════════════════════════════════════════════════════════════════════════

   Owns everything around UI preferences: local persistence ("n13-prefs" in
   localStorage), backend persistence (API.saveThemeConfig), and applying the
   selected theme to the document.

   Theme palettes live in css/themes.css and are selected by the `data-theme`
   attribute; this module never writes colour variables inline, so there is a
   single source of truth for every token.

   Load order: themes.js and this file must load before app.js (they are
   referenced at call time only, but loading first keeps the core layer below
   the features).
   ═══════════════════════════════════════════════════════════════════════════ */

/* global API, AppThemes */

const Prefs = {
  /** localStorage key shared with the pre-paint snippet in index.html. */
  KEY: "n13-prefs",

  /** Read persisted prefs into app.state (localStorage only, never throws). */
  loadLocal(app) {
    try {
      const p = JSON.parse(localStorage.getItem(this.KEY) || "{}");
      if (p.theme) app.state.theme = AppThemes.normalize(p.theme);
      if (p.accent) app.state.accent = p.accent;
      if (typeof p.sidebarCollapsed === "boolean") app.state.sidebarCollapsed = p.sidebarCollapsed;
    } catch {}
  },

  /** Persist to localStorage AND the backend theme config. */
  save(app) {
    const theme = AppThemes.normalize(app.state.theme);
    app.state.theme = theme;
    const prefs = {
      theme,
      // Kept for backend/config compatibility; the palette owns the accent.
      accent: app.state.accent,
      sidebarCollapsed: app.state.sidebarCollapsed,
      // Mirrored for the pre-paint script only; the backend setting stays
      // authoritative. This prevents an RTL flash on the next launch.
      lang: (app.state.settings && app.state.settings.language) || "en-US",
    };
    localStorage.setItem(this.KEY, JSON.stringify(prefs));
    API.saveThemeConfig(prefs).catch(() => {});
  },

  /** Persist to localStorage only (used while applying at boot). */
  saveLocalOnly(app) {
    localStorage.setItem(this.KEY, JSON.stringify({
      theme: app.state.theme,
      accent: app.state.accent,
      sidebarCollapsed: app.state.sidebarCollapsed,
      lang: (app.state.settings && app.state.settings.language) || "en-US",
    }));
  },

  /** Select a palette on the document and remember it for this mode. */
  apply(app) {
    const theme = AppThemes.normalize(app.state.theme);
    app.state.theme = theme;
    const root = document.documentElement;
    root.dataset.theme = theme;
    // Stylesheets use this for mode-dependent chrome (the title-bar icon)
    // without hardcoding theme ids.
    root.dataset.themeMode = AppThemes.mode(theme);
    AppThemes.remember(theme);
    this.applyFavicon(theme);
    this.saveLocalOnly(app);
  },

  /** Keep the browser/WebView tab icon in the active theme's palette. */
  applyFavicon(theme) {
    try {
      const link = document.querySelector && document.querySelector('link[rel="icon"]');
      if (link && typeof AppThemes.faviconDataUri === "function") {
        link.href = AppThemes.faviconDataUri(theme);
      }
    } catch {}
  },

  /** Apply and persist a specific theme id. */
  setTheme(app, id) {
    app.state.theme = AppThemes.remember(id);
    this.apply(app);
    this.save(app);
    if (app._spark) app._spark.redraw();
    if (app._sideSpark) app._sideSpark.redraw();
  },

  /** Switch between the last-used dark and light theme. */
  toggleTheme(app) {
    app.state.theme = AppThemes.next(app.state.theme);
    this.apply(app);
    this.save(app);
    if (app._spark) app._spark.redraw();
    if (app._sideSpark) app._sideSpark.redraw();
  },

  hexToRgb(hex) {
    const h = String(hex).replace("#", "");
    return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
  },

  alpha(hex, a) {
    const [r, g, b] = this.hexToRgb(hex);
    return `rgba(${r},${g},${b},${a})`;
  },

  mix(hex, amt) {
    const [r, g, b] = this.hexToRgb(hex);
    const m = (c) => Math.round(c + (255 - c) * amt);
    return `#${[m(r), m(g), m(b)].map((c) => c.toString(16).padStart(2, "0")).join("")}`;
  },
};
