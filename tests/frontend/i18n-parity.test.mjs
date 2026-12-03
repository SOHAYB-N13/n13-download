// i18n parity guard for the modular locale catalogs.
//
// The interface is translated through two layers:
//
//   * ui/frontend/js/i18n.js — the locale registry plus the two inline base
//     catalogs, `en-US` and `fa-IR`.
//   * ui/frontend/js/i18n/catalogs-*.js — one module per region; each calls
//     `I18N.registerLocale("<code>", { … })` at load time and merges into
//     `I18N.dict`.
//
// Nothing at runtime notices a key that exists only in `en-US`: `I18N.t` falls
// back to English, so a missing Persian string looks like "the translation is
// just English here" rather than a bug. This test makes that class of mistake
// loud, and does it against the files the browser actually loads — the script
// list in index.html, in order — so the guard cannot drift away from the
// shipped bundle.
//
// Duplicate keys are checked too: a repeated key inside one catalog block is
// valid JavaScript and silently wins with its last value, which makes an edit
// look applied when it was actually overwritten.

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import assert from "node:assert/strict";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontend = path.resolve(__dirname, "../../ui/frontend");

const EN = "en-US";
const FA = "fa-IR";

const html = fs.readFileSync(path.join(frontend, "index.html"), "utf8");

// The page is the loading contract. Read the i18n scripts from it, in order,
// instead of hard-coding file names: a catalog module that is never included
// in index.html must fail here rather than silently ship as dead code.
const scripts = [...html.matchAll(/<script src="([^"]+)"><\/script>/g)]
  .map((m) => m[1])
  .filter((src) => src === "js/i18n.js" || src.startsWith("js/i18n/"));

assert.ok(
  scripts.length >= 2,
  `index.html must load i18n.js and at least one catalog module (found ${scripts.length})`,
);
assert.equal(scripts[0], "js/i18n.js", "i18n.js must load before the catalog modules");

const sources = new Map(scripts.map((src) => [src, fs.readFileSync(path.join(frontend, src), "utf8")]));
const i18nSource = sources.get("js/i18n.js");
const catalogScripts = scripts.slice(1);

// `const I18N` is a lexical binding, so the bundle is evaluated and read back
// in the same eval scope — the same order the browser uses for <script> tags.
const bundle = scripts.map((src) => sources.get(src)).join("\n;\n");
const I18N = (0, eval)(bundle + "\n;I18N");

const codes = I18N.locales.map((l) => l.code);
const enKeys = Object.keys(I18N.dict[EN] || {});
const faKeys = Object.keys(I18N.dict[FA] || {});

// ── Catalog blocks, for the duplicate-key scan ─────────────────────────────
// Keys are written one per line as `"key": "value"`, so a line-anchored match
// cannot mistake a colon inside a translated sentence for a key.
const KEY_LINE = /^\s*"([^"]+)"\s*:\s*"/gm;

function duplicateKeys(block) {
  const counts = new Map();
  for (const match of block.matchAll(KEY_LINE)) {
    counts.set(match[1], (counts.get(match[1]) || 0) + 1);
  }
  return [...counts].filter(([, n]) => n > 1).map(([key]) => key);
}

const blocks = [];

// Inline catalogs in i18n.js: `"en-US": { … }` then `"fa-IR": { … }`.
const enStart = i18nSource.indexOf(`"${EN}": {`);
const faStart = i18nSource.indexOf(`"${FA}": {`);
const metaStart = i18nSource.indexOf("locale(code) {");
assert.ok(enStart !== -1 && faStart !== -1 && metaStart > faStart, "could not locate the inline catalogs in i18n.js");
blocks.push({ label: `i18n.js ${EN}`, block: i18nSource.slice(enStart, faStart) });
blocks.push({ label: `i18n.js ${FA}`, block: i18nSource.slice(faStart, metaStart) });

// Registered catalogs: each module may hold several `registerLocale` blocks.
for (const src of catalogScripts) {
  const text = sources.get(src);
  const starts = [...text.matchAll(/I18N\.registerLocale\("([^"]+)"/g)];
  starts.forEach((match, index) => {
    const from = match.index;
    const to = index + 1 < starts.length ? starts[index + 1].index : text.length;
    blocks.push({ label: `${src} ${match[1]}`, block: text.slice(from, to) });
  });
}

// ── Tests ──────────────────────────────────────────────────────────────────

test("every selectable locale loads a catalog and nothing else is registered", () => {
  assert.equal(new Set(codes).size, codes.length, "duplicate locale code in the registry");
  assert.ok(codes.length >= 60, `expected the shipped locale set, got ${codes.length} locales`);
  assert.deepEqual(
    Object.keys(I18N.dict).sort(),
    [...codes].sort(),
    "the registry and the loaded catalogs must name the same locales",
  );
});

test("both locales define the same keys", () => {
  assert.ok(enKeys.length >= 1000, `expected the full English catalog, got ${enKeys.length} keys`);
  const missingFa = enKeys.filter((k) => !(k in I18N.dict[FA]));
  const extraFa = faKeys.filter((k) => !(k in I18N.dict[EN]));
  assert.deepEqual(missingFa, [], "keys present in en-US but missing from fa-IR");
  assert.deepEqual(extraFa, [], "keys present in fa-IR but missing from en-US");
});

test("every loaded locale defines the full English key set", () => {
  // A locale that lacks a key silently renders English at runtime, so the
  // catalogs are checked against the English key set, not against each other.
  const problems = [];
  for (const code of codes) {
    const dict = I18N.dict[code] || {};
    const missing = enKeys.filter((k) => !(k in dict));
    const extra = Object.keys(dict).filter((k) => !(k in I18N.dict[EN]));
    if (missing.length || extra.length) {
      problems.push(`${code}: ${missing.length} missing, ${extra.length} extra`);
    }
  }
  assert.deepEqual(problems, []);
});

test("no locale has an empty value", () => {
  const empty = [];
  for (const code of codes) {
    for (const [key, value] of Object.entries(I18N.dict[code] || {})) {
      if (!String(value).trim()) empty.push(`${code}:${key}`);
    }
  }
  assert.deepEqual(empty, []);
});

test("no key is declared twice inside one locale", () => {
  // One block per locale: the two inline catalogs plus one registerLocale call
  // per shipped locale. A block that registers nothing would hide duplicates.
  assert.equal(blocks.length, codes.length, "expected exactly one catalog block per locale");
  const dupes = blocks
    .map(({ label, block }) => ({ label, keys: duplicateKeys(block) }))
    .filter((entry) => entry.keys.length > 0)
    .map((entry) => `${entry.label}: ${entry.keys.join(", ")}`);
  assert.deepEqual(dupes, []);
});

test("lookup falls back to en-US and then to the caller's fallback", () => {
  // Exercises the real I18N.t, so the fallbacks used throughout the frontend
  // are checked against the shipped implementation rather than a copy of it.
  const previous = I18N.lang;
  try {
    I18N.lang = EN;
    assert.equal(I18N.t("nav.downloads"), "Downloads");
    I18N.lang = FA;
    assert.equal(I18N.t("nav.downloads"), "دانلودها");
    assert.equal(I18N.t("does.not.exist", "Fallback"), "Fallback");
    assert.equal(I18N.t("does.not.exist"), "does.not.exist");

    // Preferences saved by older builds still hold the short codes.
    assert.equal(I18N.normalizeLang("en"), EN);
    assert.equal(I18N.normalizeLang("fa"), FA);
    assert.equal(I18N.normalizeLang("xx-unknown"), EN);
    assert.equal(I18N.dirOf(FA), "rtl");
    assert.equal(I18N.dirOf(EN), "ltr");
  } finally {
    I18N.lang = previous;
  }
});

test("the queue page's strings exist in both locales", () => {
  // The Queue page is rendered entirely from JS, so a missing key there shows
  // up as untranslated English text rather than a visible error.
  const required = enKeys.filter((k) => k.startsWith("queue."));
  assert.ok(required.length > 50, `expected a substantial queue vocabulary, got ${required.length}`);
  required.forEach((k) => {
    assert.ok(k in I18N.dict[FA], `queue key missing from fa-IR: ${k}`);
    assert.ok(String(I18N.dict[FA][k]).trim().length > 0, `empty fa-IR value: ${k}`);
  });
});
