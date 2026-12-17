// Focused tests for the theme preference layer (themes.js + prefs.js).
//
// The old accent picker wrote colour variables inline, so a bad stored value
// could blank the primary button.  Themes now own every colour token in CSS;
// this file pins the contract:
//   - stored ids are normalised, and legacy "dark"/"light" map to the same
//     look the user already had;
//   - applying a theme writes only data-theme/data-theme-mode, never inline
//     colour variables;
//   - the header toggle remembers the last dark and light choice;
//   - the selected theme is persisted and restored.

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import assert from "node:assert/strict";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const THEMES_JS = path.resolve(__dirname, "../../ui/frontend/js/core/themes.js");
const PREFS_JS = path.resolve(__dirname, "../../ui/frontend/js/core/prefs.js");

const saveCalls = [];
globalThis.window = globalThis;
globalThis.localStorage = {
  _data: new Map(),
  getItem(k) {
    return this._data.has(k) ? this._data.get(k) : null;
  },
  setItem(k, v) {
    this._data.set(k, String(v));
  },
  removeItem(k) {
    this._data.delete(k);
  },
};
globalThis.API = {
  saveThemeConfig(prefs) {
    saveCalls.push(prefs);
    return Promise.resolve();
  },
};

const inlineProps = [];
const dataset = {};
globalThis.document = {
  documentElement: {
    dataset,
    style: {
      setProperty(name, value) {
        inlineProps.push([name, value]);
      },
    },
  },
};

const source = fs.readFileSync(THEMES_JS, "utf8") + "\n" + fs.readFileSync(PREFS_JS, "utf8");
const { AppThemes, Prefs } = (0, eval)(source + "\n;({ AppThemes, Prefs })");

function reset() {
  localStorage._data.clear();
  saveCalls.length = 0;
  inlineProps.length = 0;
  for (const key of Object.keys(dataset)) delete dataset[key];
  AppThemes._last = Object.create(null);
}

function makeApp(theme = "crimson") {
  return {
    state: {
      theme,
      accent: "#C42B3F",
      sidebarCollapsed: false,
      settings: { language: "en-US" },
    },
  };
}

test("normalize accepts all eight theme ids", () => {
  const ids = [
    "obsidian", "crimson", "midnight", "evergreen",
    "noir", "titanium", "arctic", "ivory",
  ];
  assert.deepEqual(AppThemes.ids(), ids);
  for (const id of ids) assert.equal(AppThemes.normalize(id), id);
});

test("legacy dark/light map to the current default palettes", () => {
  assert.equal(AppThemes.normalize("dark"), "crimson");
  assert.equal(AppThemes.normalize("light"), "arctic");
  assert.equal(AppThemes.normalize("DARK"), "crimson");
});

test("unknown or empty values fall back to the default dark theme", () => {
  for (const bad of ["", null, undefined, "indigo", "crimson ", 42]) {
    assert.equal(AppThemes.normalize(bad), "crimson", String(bad));
  }
});

test("apply selects the palette through data attributes only", () => {
  reset();
  const app = makeApp("midnight");
  Prefs.apply(app);

  assert.equal(dataset.theme, "midnight");
  assert.equal(dataset.themeMode, "dark");
  assert.equal(app.state.theme, "midnight");
  assert.deepEqual(inlineProps, [], "the theme must not write inline colour variables");
});

test("light themes set the light mode marker", () => {
  reset();
  const app = makeApp("ivory");
  Prefs.apply(app);
  assert.equal(dataset.theme, "ivory");
  assert.equal(dataset.themeMode, "light");
});

test("applying an unknown stored theme repairs it to the default", () => {
  reset();
  const app = makeApp("legacy-blue");
  Prefs.apply(app);
  assert.equal(app.state.theme, "crimson");
  assert.equal(dataset.theme, "crimson");
});

test("loadLocal restores the saved theme and migrates legacy ids", () => {
  reset();
  localStorage.setItem("n13-prefs", JSON.stringify({ theme: "light" }));
  const app = makeApp("crimson");
  Prefs.loadLocal(app);
  assert.equal(app.state.theme, "arctic");

  localStorage.setItem("n13-prefs", JSON.stringify({ theme: "evergreen" }));
  const restored = makeApp();
  Prefs.loadLocal(restored);
  assert.equal(restored.state.theme, "evergreen");
});

test("save writes the normalised id to localStorage and the backend", () => {
  reset();
  const app = makeApp("dark");
  Prefs.save(app);

  assert.equal(app.state.theme, "crimson");
  const local = JSON.parse(localStorage.getItem("n13-prefs"));
  assert.equal(local.theme, "crimson");
  assert.equal(saveCalls.length, 1);
  assert.equal(saveCalls[0].theme, "crimson");
});

test("setTheme applies, persists and can be restored on a new launch", () => {
  reset();
  const app = makeApp();
  Prefs.setTheme(app, "titanium");

  assert.equal(app.state.theme, "titanium");
  assert.equal(dataset.theme, "titanium");

  const nextLaunch = makeApp("crimson");
  Prefs.loadLocal(nextLaunch);
  assert.equal(nextLaunch.state.theme, "titanium");
});

test("a theme change redraws both speed meters", () => {
  reset();
  const app = makeApp("crimson");
  let main = 0;
  let side = 0;
  app._spark = { redraw() { main += 1; } };
  app._sideSpark = { redraw() { side += 1; } };

  Prefs.setTheme(app, "arctic");
  assert.ok(main > 0, "dashboard sparkline was not redrawn");
  assert.ok(side > 0, "sidebar sparkline was not redrawn");

  main = 0;
  side = 0;
  Prefs.toggleTheme(app);
  assert.ok(main > 0, "dashboard sparkline was not redrawn by the toggle");
  assert.ok(side > 0, "sidebar sparkline was not redrawn by the toggle");
});

test("apply repaints the favicon from each theme's real palette", () => {
  reset();
  const link = { href: "" };
  globalThis.document.querySelector = (selector) => (selector.includes('rel="icon"') ? link : null);
  try {
    const palettes = Object.entries(AppThemes.ICON_PALETTES);
    assert.equal(palettes.length, 8);
    for (const [id, palette] of palettes) {
      const app = makeApp(id);
      Prefs.apply(app);
      assert.ok(link.href.startsWith("data:image/svg+xml,"), `${id} favicon was not updated`);
      const svg = decodeURIComponent(link.href.slice("data:image/svg+xml,".length));
      assert.ok(svg.includes(palette.accent), `${id} favicon missing its accent`);
      assert.ok(svg.includes(palette.bgApp), `${id} favicon missing its background`);
    }
  } finally {
    delete globalThis.document.querySelector;
  }
});

test("the header toggle alternates modes and remembers the last choice", () => {
  reset();
  const app = makeApp("crimson");

  Prefs.toggleTheme(app);
  assert.equal(app.state.theme, "arctic");

  Prefs.setTheme(app, "noir");
  Prefs.setTheme(app, "ivory");

  Prefs.toggleTheme(app);
  assert.equal(app.state.theme, "noir", "returning to dark should use the last dark theme");

  Prefs.toggleTheme(app);
  assert.equal(app.state.theme, "ivory", "returning to light should use the last light theme");
});
