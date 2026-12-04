/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Core: Application themes
   ═══════════════════════════════════════════════════════════════════════════

   The theme registry shared by the settings picker, the title-bar toggle and
   the preference layer.  Palettes themselves live in css/themes.css; this file
   only describes them (id, display name, dark/light mode) and normalises
   whatever the backend or an older version stored.

   Legacy values are mapped rather than discarded: "dark" was the red-accent
   palette, so it becomes Crimson, and "light" becomes Arctic.  That keeps an
   existing installation looking the same after the update.
   ═══════════════════════════════════════════════════════════════════════════ */

const AppThemes = {
  DEFAULT_DARK: "crimson",
  DEFAULT_LIGHT: "arctic",

  /** Display order is the order of the picker: dark group, then light group. */
  LIST: [
    { id: "obsidian", name: "Obsidian", mode: "dark" },
    { id: "crimson", name: "Crimson", mode: "dark" },
    { id: "midnight", name: "Midnight", mode: "dark" },
    { id: "evergreen", name: "Evergreen", mode: "dark" },
    { id: "noir", name: "Noir", mode: "dark" },
    { id: "titanium", name: "Titanium", mode: "dark" },
    { id: "arctic", name: "Arctic", mode: "light" },
    { id: "ivory", name: "Ivory", mode: "light" },
  ],

  /** Themes last used per mode, so the header toggle remembers the choice. */
  _last: Object.create(null),

  ids() {
    return this.LIST.map((t) => t.id);
  },

  byId(id) {
    return this.LIST.find((t) => t.id === id) || null;
  },

  mode(id) {
    const theme = this.byId(id);
    return theme ? theme.mode : "dark";
  },

  isLight(id) {
    return this.mode(id) === "light";
  },

  defaultForMode(mode) {
    return mode === "light" ? this.DEFAULT_LIGHT : this.DEFAULT_DARK;
  },

  /** Map legacy ids and unknown values onto a real theme. Never returns "". */
  normalize(value) {
    const id = String(value == null ? "" : value).trim().toLowerCase();
    if (id === "dark") return this.DEFAULT_DARK;
    if (id === "light") return this.DEFAULT_LIGHT;
    return this.byId(id) ? id : this.DEFAULT_DARK;
  },

  /** The theme to switch to when the title-bar button is pressed. */
  next(id) {
    const current = this.normalize(id);
    const targetMode = this.mode(current) === "light" ? "dark" : "light";
    return this._last[targetMode] || this.defaultForMode(targetMode);
  },

  /** Remember a theme as the most recent choice for its mode. */
  remember(id) {
    const theme = this.normalize(id);
    this._last[this.mode(theme)] = theme;
    return theme;
  },
};
