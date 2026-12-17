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

  /**
   * Palette values used to paint the favicon in the current theme.  These are
   * the same eight palettes the native icon generator renders to .ico files
   * (tools/make_icon.py) and the CSS variables used by the inline brand mark.
   */
  ICON_PALETTES: {
    obsidian: { bgApp: "#0A0C10", bgEl: "#1B2028", accent: "#C9D1DB", accentHi: "#E8EDF4", border: "#3A434F" },
    crimson: { bgApp: "#0B0A0B", bgEl: "#201A1C", accent: "#C42B3F", accentHi: "#D13F52", border: "#4A3A3D" },
    midnight: { bgApp: "#070C16", bgEl: "#172236", accent: "#4C86B8", accentHi: "#6AA3D2", border: "#33465F" },
    evergreen: { bgApp: "#070E0B", bgEl: "#16251E", accent: "#3FA57C", accentHi: "#5CC79C", border: "#2E4A3E" },
    noir: { bgApp: "#0A0707", bgEl: "#22181A", accent: "#8E3B46", accentHi: "#AC5A65", border: "#4B3638" },
    titanium: { bgApp: "#0F1113", bgEl: "#24292E", accent: "#A9B2BB", accentHi: "#CFD6DD", border: "#41474D" },
    arctic: { bgApp: "#E7EDF4", bgEl: "#FBFCFE", accent: "#2F6690", accentHi: "#245377", border: "#B8C7D8" },
    ivory: { bgApp: "#F0EADD", bgEl: "#FCF9F2", accent: "#8A6A3B", accentHi: "#6F5126", border: "#D1C5B0" },
  },

  /** Themes last used per mode, so the header toggle remembers the choice. */
  _last: Object.create(null),

  _mixHex(a, b, t) {
    const parse = (value) => {
      const h = String(value).replace("#", "");
      return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
    };
    const ca = parse(a), cb = parse(b);
    return "#" + ca.map((v, i) => Math.round(v + (cb[i] - v) * t).toString(16).padStart(2, "0")).join("");
  },

  /** The N13 wordmark icon as a data-URI favicon in *id*'s palette. */
  faviconDataUri(id) {
    const key = this.normalize(id);
    const p = this.ICON_PALETTES[key] || this.ICON_PALETTES.crimson;
    const light = this.mode(key) === "light";
    const markTop = this._mixHex(p.accentHi, "#ffffff", light ? 0.42 : 0.34);
    const markBot = this._mixHex(p.accent, "#000000", light ? 0.12 : 0.18);
    const svg =
      `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">` +
      `<defs>` +
      `<linearGradient id="t" x1="0" y1="0" x2="0.35" y2="1"><stop offset="0" stop-color="${p.bgEl}"/><stop offset="1" stop-color="${p.bgApp}"/></linearGradient>` +
      `<linearGradient id="m" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${markTop}"/><stop offset=".55" stop-color="${p.accent}"/><stop offset="1" stop-color="${markBot}"/></linearGradient>` +
      `<clipPath id="c"><rect width="512" height="512" rx="115"/></clipPath>` +
      `</defs>` +
      `<g clip-path="url(#c)">` +
      `<rect width="512" height="512" fill="url(#t)"/>` +
      `<polygon points="0,0 512,0 0,512" fill="#fff" opacity=".04"/>` +
      `</g>` +
      `<rect x="2.5" y="2.5" width="507" height="507" rx="112.5" fill="none" stroke="${p.border}" stroke-width="5"/>` +
      `<g font-family="Bahnschrift,'Segoe UI',sans-serif" font-size="293" font-weight="700" font-stretch="semi-condensed" text-anchor="middle">` +
      `<text x="256" y="345" fill="#000" opacity=".34">N13</text>` +
      `<text x="256" y="337" fill="url(#m)">N13</text>` +
      `</g>` +
      `<path d="M226 425 L256 455 L286 425" fill="none" stroke="#000" stroke-opacity=".30" stroke-width="22" stroke-linecap="round" stroke-linejoin="round"/>` +
      `<path d="M226 418 L256 448 L286 418" fill="none" stroke="url(#m)" stroke-width="22" stroke-linecap="round" stroke-linejoin="round"/>` +
      `</svg>`;
    return "data:image/svg+xml," + encodeURIComponent(svg);
  },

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
