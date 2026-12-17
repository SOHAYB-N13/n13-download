// Sidebar category navigation and legacy category compatibility.
//
// The expanded Downloads group owns the seven destinations; History, Batch,
// Queue and Dashboard remain separate destinations outside it.  Stored legacy
// categories must still appear under the current six-category vocabulary
// without rewriting the task rows.

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import assert from "node:assert/strict";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "../..");
const HTML = path.join(ROOT, "ui/frontend/index.html");
const UTILS_JS = path.join(ROOT, "ui/frontend/js/utils.js");
const VIEW_JS = path.join(ROOT, "ui/frontend/js/features/downloads/downloads-view.js");

globalThis.window = globalThis;
globalThis.document = { createElement: () => ({ innerHTML: "" }), querySelectorAll: () => [] };
globalThis.API = { logJs() {} };
const DICT = { "category.Music": "Audio" };
globalThis.I18N = {
  t: (k, f) => (k in DICT ? DICT[k] : (f !== undefined ? f : k)),
  fmt: (k, v, f) => f,
  onChange() {},
};
globalThis.Components = {};
globalThis.console = console;

const Utils = (0, eval)(fs.readFileSync(UTILS_JS, "utf8") + "\n;Utils");
globalThis.Utils = Utils;
const DownloadsView = (0, eval)(fs.readFileSync(VIEW_JS, "utf8") + "\n;DownloadsView");

test("the expanded Downloads group contains exactly the seven category destinations", () => {
  const html = fs.readFileSync(HTML, "utf8");
  const start = html.indexOf('id="navGroupDownloads"');
  const end = html.indexOf('data-nav-group="workspace"');
  assert.ok(start > 0 && end > start, "could not locate the Downloads and workspace groups");
  const block = html.slice(start, end);
  const cats = [...block.matchAll(/data-nav-cat="([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(cats, ["all", "Images", "Videos", "Audio", "Documents", "Archives", "Other"]);
});

test("History, Batch Download, Queue and Dashboard remain separate destinations", () => {
  const html = fs.readFileSync(HTML, "utf8");
  const start = html.indexOf('data-nav-group="workspace"');
  const end = html.indexOf('data-nav-group="tools"');
  assert.ok(start > 0 && end > start, "could not locate the workspace and tools groups");
  const block = html.slice(start, end);
  for (const page of ["history", "batch", "queue", "dashboard"]) {
    assert.ok(block.includes(`data-page="${page}"`), `${page} is missing from the standalone group`);
  }
});

test("legacy task categories map onto the current six categories", () => {
  assert.equal(DownloadsView.taskCategory({ category: "Music" }), "Audio");
  assert.equal(DownloadsView.taskCategory({ category: "Programs" }), "Other");
  assert.equal(DownloadsView.taskCategory({ category: "General" }), "Other");
  assert.equal(DownloadsView.taskCategory({ category: "Images" }), "Images");
  assert.equal(DownloadsView.taskCategory({ category: "custom" }), "Other");
  assert.equal(DownloadsView.taskCategory({}), "Other");
});

test("category filtering includes legacy rows under their mapped category", () => {
  const tasks = [
    { id: "a", category: "Music" },
    { id: "b", category: "Audio" },
    { id: "c", category: "Programs" },
    { id: "d", category: "Images" },
  ];
  const app = (catFilter) => ({
    state: {
      downloads: Object.fromEntries(tasks.map((t) => [t.id, t])),
      filter: "all",
      catFilter,
      search: "",
      sortKey: "newest",
      sortDir: -1,
      activeProject: "all",
    },
  });
  assert.deepEqual(DownloadsView.filteredTasks(app("Audio")).map((t) => t.id).sort(), ["a", "b"]);
  assert.deepEqual(DownloadsView.filteredTasks(app("Other")).map((t) => t.id).sort(), ["c"]);
  assert.deepEqual(DownloadsView.filteredTasks(app("Images")).map((t) => t.id), ["d"]);
  assert.equal(DownloadsView.filteredTasks(app("all")).length, 4);
});

test("Audio uses the existing localized Music key so no new catalog keys are needed", () => {
  assert.equal(Utils.categoryKey("Audio"), "Music");
  assert.equal(Utils.categoryLabel("Audio"), "Audio");
  assert.equal(Utils.categoryLabel("Music"), "Audio");
});
