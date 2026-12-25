// Multi-Internet Boost UI contract:
//  - exact one-time prompt copy and buttons;
//  - accepted / declined / automatic choices passed to add_download;
//  - no prompt with one connection or when automatic Boost is on;
//  - settings section + mobile-data warning exist;
//  - unobtrusive row status for active/continuing/fallback and nothing for normal rows.

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import assert from "node:assert/strict";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const JS = path.resolve(__dirname, "../../ui/frontend/js");
const CSS = path.resolve(__dirname, "../../ui/frontend/css");
const read = (rel) => fs.readFileSync(path.resolve(JS, rel), "utf8");

function makeI18N() {
  return {
    t: (key, fallback) => (fallback !== undefined ? fallback : key),
    fmt: (key, vars, fallback) => {
      let s = fallback !== undefined ? fallback : key;
      for (const [k, v] of Object.entries(vars || {})) {
        s = s.split(`{${k}}`).join(String(v));
      }
      return s;
    },
  };
}

function stubEl() {
  return {
    html: "",
    textContent: "",
    className: "",
    hidden: false,
    style: {},
    dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    addEventListener() {},
    setAttribute() {},
    getAttribute: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    insertAdjacentHTML() {},
    outerHTML: "",
    focus() {},
  };
}

// �� 1. Prompt copy / buttons / choice resolution ����������������������������

test("boost prompt uses the exact copy and returns boost/normal", async () => {
  globalThis.I18N = makeI18N();
  globalThis.Utils = { icon: () => "", escapeHtml: (s) => String(s) };
  let modal = null;
  globalThis.ModalUI = {
    showModal(html, opts) {
      const handlers = {};
      modal = {
        html, opts, footer: "",
        setFooter(f) { this.footer = f; },
        qs(sel) {
          if (!handlers[sel]) {
            handlers[sel] = {
              addEventListener: (ev, fn) => { handlers[sel].click = fn; },
              focus() {},
            };
          }
          return handlers[sel];
        },
        click(sel) { handlers[sel].click(); },
        close() { this.closed = true; if (opts.onClose) opts.onClose(); },
      };
      return modal;
    },
  };
  const DialogsUI = (0, eval)(read("components/dialogs.js") + "\n;DialogsUI");

  const p1 = DialogsUI.boostPrompt({ meteredAvailable: false });
  assert.match(
    modal.html,
    /Two internet connections are available\. Would you like to combine them for a faster download\?/,
  );
  assert.match(modal.footer, /Use both connections/);
  assert.match(modal.footer, /Download normally/);
  assert.ok(!modal.html.includes("mobile data"), "no metered warning when not metered");
  modal.click("#bpBoth");
  assert.equal(await p1, "boost");

  const p2 = DialogsUI.boostPrompt({ meteredAvailable: true });
  assert.match(modal.html, /One of these connections may use mobile data or be metered\./);
  modal.click("#bpNormal");
  assert.equal(await p2, "normal");

  const p3 = DialogsUI.boostPrompt();
  modal.opts.onClose(); // closing the dialog = Download normally
  assert.equal(await p3, "normal");
});

// �� 2. Add-download prompt gating and argument passing ����������������������

test("add-download asks once with two connections and forwards the choice", async () => {
  globalThis.I18N = makeI18N();
  globalThis.Utils = { escapeHtml: (s) => String(s) };
  const AddDownload = (0, eval)(
    read("features/add-download/add-download.js") + "\n;AddDownload",
  );

  let availability = {
    available: true, auto: false, connection_count: 2,
    metered_available: false, connections: [{ name: "Ethernet" }, { name: "Ethernet 2" }],
  };
  let promptResult = "boost";
  let promptCalls = 0;
  let availabilityCalls = 0;
  let addCalls = [];
  let nextId = "tid-1";
  globalThis.API = {
    getBoostAvailability: async () => { availabilityCalls++; return availability; },
    checkDuplicate: async () => null,
    addDownload: async (...args) => { addCalls.push(args); return nextId; },
    logJs() {},
  };
  globalThis.Components = {
    boostPrompt: async () => { promptCalls++; return promptResult; },
    conflictPrompt: async () => "cancel",
  };
  const app = { state: { settings: { duplicate_policy: "ask", boost_auto: false } } };

  // Accept -> boost mode, one prompt, one add call.
  await AddDownload.resolveConflict(
    app, "https://x.test/file.bin", "C:/dl", "file.bin", "", true, "",
  );
  assert.equal(promptCalls, 1);
  assert.equal(availabilityCalls, 1);
  assert.equal(addCalls.length, 1);
  assert.equal(addCalls[0][14], "boost");

  // Decline -> normal mode.
  promptResult = "normal";
  await AddDownload.resolveConflict(
    app, "https://x.test/file2.bin", "C:/dl", "file2.bin", "", true, "",
  );
  assert.equal(promptCalls, 2);
  assert.equal(addCalls[1][14], "normal");

  // Automatic Boost enabled -> no availability call, no prompt, auto mode.
  app.state.settings.boost_auto = true;
  availabilityCalls = 0;
  promptCalls = 0;
  await AddDownload.resolveConflict(
    app, "https://x.test/file3.bin", "C:/dl", "file3.bin", "", true, "",
  );
  assert.equal(availabilityCalls, 0);
  assert.equal(promptCalls, 0);
  assert.equal(addCalls[2][14], "auto");

  // One eligible connection -> no prompt, normal path.
  app.state.settings.boost_auto = false;
  availability = { available: false, auto: false, connection_count: 1, connections: [] };
  await AddDownload.resolveConflict(
    app, "https://x.test/file4.bin", "C:/dl", "file4.bin", "", true, "",
  );
  assert.equal(promptCalls, 0);
  assert.equal(addCalls[3][14], "normal");

  // Cancelling a duplicate conflict never shows the Boost prompt or adds.
  promptCalls = 0;
  const before = addCalls.length;
  globalThis.API.checkDuplicate = async () => ({ reason: "same_url", has_active: true });
  await AddDownload.resolveConflict(
    app, "https://x.test/dup.bin", "C:/dl", "dup.bin", "", true, "",
  );
  assert.equal(promptCalls, 0);
  assert.equal(addCalls.length, before);
});

// �� 3. Settings section and warning ����������������������������������������

test("settings exposes the Multi-Internet Boost section with warning", () => {
  globalThis.I18N = makeI18N();
  const SettingsUI = (0, eval)(
    read("features/settings/settings.js") + "\n;SettingsUI",
  );
  const sections = SettingsUI._settingsDef();
  const boost = sections.find((s) => s.id === "boost");
  assert.ok(boost, "Boost settings section missing");
  assert.equal(boost.group, "connection");
  const keys = boost.fields.map((f) => f.key);
  assert.ok(keys.includes("boost_auto"));
  assert.ok(keys.includes("boost_allow_metered"));
  assert.ok(keys.includes("_boost_warning"));
  const auto = boost.fields.find((f) => f.key === "boost_auto");
  const allow = boost.fields.find((f) => f.key === "boost_allow_metered");
  const warn = boost.fields.find((f) => f.key === "_boost_warning");
  assert.equal(auto.type, "toggle");
  assert.equal(allow.type, "toggle");
  assert.equal(warn.type, "boostinfo");
  assert.match(auto.hint, /Off by default/i);
  assert.match(warn.hint, /Metered or mobile connections are excluded from automatic Boost/i);
});

test("boost settings warning renders detected connections and metered note", () => {
  globalThis.I18N = makeI18N();
  globalThis.Utils = { icon: () => "", escapeHtml: (s) => String(s) };
  const SettingsUI = (0, eval)(
    read("features/settings/settings.js") + "\n;SettingsUI",
  );
  const html = SettingsUI._fieldHtml(
    { key: "_boost_warning", label: "Mobile data warning", hint: "warning", type: "boostinfo", wide: true },
    {},
    {
      boostInfo: {
        connections: [
          { name: "Ethernet", kind: "ethernet", metered: false },
          { name: "Mobile Hotspot", kind: "wifi", metered: true },
        ],
      },
    },
  );
  assert.match(html, /boost-panel/);
  assert.match(html, /boost-alert/);
  assert.match(html, /Ethernet/);
  assert.match(html, /Mobile Hotspot/);
  assert.match(html, /is-metered/);
  assert.match(html, /May use mobile data/);
  const css = fs.readFileSync(path.join(CSS, "settings.css"), "utf8");
  assert.match(css, /\.boost-alert\s*\{/);
  assert.match(css, /var\(--warning\)/);
  assert.match(css, /var\(--warning-soft\)/);
});

// �� 4. Unobtrusive row status ����������������������������������������������

test("download row shows Boost status and stays blank for normal downloads", () => {
  globalThis.I18N = makeI18N();
  globalThis.Utils = {
    icon: () => "<svg></svg>",
    escapeHtml: (s) => String(s),
    formatSpeed: (bps) => `${(Number(bps || 0) / 1e6).toFixed(1)} MB/s`,
  };
  const DownloadRowUI = (0, eval)(
    read("components/download-row.js") + "\n;DownloadRowUI",
  );
  assert.equal(DownloadRowUI._boostHtml({ id: "normal" }), "");
  assert.equal(DownloadRowUI._boostHtml({ boost_status: {} }), "");

  const active = DownloadRowUI._boostHtml({
    boost_status: {
      active: true,
      state: "active",
      combined_speed_bps: 5_000_000,
      connections: [
        { id: "a", name: "Ethernet", speed_bps: 3_000_000, state: "active" },
        { id: "b", name: "Ethernet 2", speed_bps: 2_000_000, state: "active" },
      ],
    },
  });
  assert.match(active, /class="dl-boost"/);
  assert.match(active, /data-state="active"/);
  assert.match(active, /Boost · 5\.0 MB\/s/);
  assert.match(active, /title="Ethernet: 3\.0 MB\/s · Ethernet 2: 2\.0 MB\/s"/);

  const continuing = DownloadRowUI._boostHtml({
    boost_status: {
      active: true,
      state: "continuing_on_one",
      combined_speed_bps: 2_000_000,
      connections: [
        { id: "a", name: "Ethernet", speed_bps: 2_000_000, state: "active" },
        { id: "b", name: "Ethernet 2", speed_bps: 0, state: "failed" },
      ],
    },
  });
  assert.match(continuing, /data-state="continuing_on_one"/);
  assert.match(continuing, /continuing on Ethernet · 2\.0 MB\/s/);
  assert.match(continuing, /Ethernet 2: 0\.0 MB\/s/);

  const fallback = DownloadRowUI._boostHtml({
    boost_status: { active: false, state: "fallback", connections: [] },
  });
  assert.match(fallback, /data-state="fallback"/);
  assert.match(fallback, /Boost unavailable · standard connection/);
  const css = fs.readFileSync(path.join(CSS, "downloads.css"), "utf8");
  assert.match(css, /\.dl-boost\s*\{/);
  assert.match(css, /data-state="continuing_on_one"/);
  assert.match(css, /data-state="fallback"/);
});
