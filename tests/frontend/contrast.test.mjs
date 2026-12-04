// Contrast guard for all eight application themes.
//
// Every text token is checked against every surface it can land on, and the
// on-colour of filled buttons is checked against both ends of its gradient.
// 4.5:1 is the WCAG AA threshold for normal text, which is what all of these
// are (they are 11-13px).
//
// The registry and the stylesheet must agree: a card that selects a theme with
// no palette would leave the previous colours in place.

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import assert from "node:assert/strict";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const CSS = path.resolve(__dirname, "../../ui/frontend/css/themes.css");
const REGISTRY = path.resolve(__dirname, "../../ui/frontend/js/core/themes.js");
const src = fs.readFileSync(CSS, "utf8");
const registry = fs.readFileSync(REGISTRY, "utf8");

/** Pull `--name: #hex` declarations out of one rule block. */
function block(selector) {
  const start = src.indexOf(selector);
  assert.notEqual(start, -1, `missing rule ${selector}`);
  const open = src.indexOf("{", start);
  const close = src.indexOf("}", open);
  const body = src.slice(open + 1, close);
  const out = {};
  for (const m of body.matchAll(/(--[\w-]+)\s*:\s*(#[0-9A-Fa-f]{6})\s*;/g)) {
    out[m[1]] = m[2];
  }
  return out;
}

function luminance(hex) {
  const ch = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255);
  const lin = ch.map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
}

function ratio(fg, bg) {
  const a = luminance(fg);
  const b = luminance(bg);
  const [hi, lo] = a > b ? [a, b] : [b, a];
  return (hi + 0.05) / (lo + 0.05);
}

const IDS = ["obsidian", "crimson", "midnight", "evergreen", "noir", "titanium", "arctic", "ivory"];
const registryIds = [...registry.matchAll(/\bid:\s*"([a-z]+)"/g)].map((m) => m[1]);
const THEMES = Object.fromEntries(IDS.map((id) => [id, block(`[data-theme="${id}"]`)]));

const FOREGROUNDS = [
  "--text-1", "--text-2", "--text-3", "--accent-text",
  "--success", "--warning", "--danger", "--info", "--violet",
];
const SURFACES = ["--bg-app", "--bg-secondary", "--bg-card", "--bg-elevated"];

test("the registry and the stylesheet define the same eight themes", () => {
  assert.deepEqual(registryIds, IDS);
});

for (const [name, tokens] of Object.entries(THEMES)) {
  test(`${name}: every text token clears 4.5:1 on every surface`, () => {
    for (const token of [...FOREGROUNDS, ...SURFACES, "--accent", "--accent-hi", "--on-accent", "--on-danger"]) {
      assert.match(tokens[token] || "", /^#[0-9A-Fa-f]{6}$/, `${name} is missing ${token}`);
    }
    const failures = [];
    for (const fg of FOREGROUNDS) {
      for (const bg of SURFACES) {
        const r = ratio(tokens[fg], tokens[bg]);
        if (r < 4.5) {
          failures.push(`${fg} ${tokens[fg]} on ${bg} ${tokens[bg]} = ${r.toFixed(2)}:1`);
        }
      }
    }
    assert.deepEqual(failures, [], `${name} contrast below AA:\n  ${failures.join("\n  ")}`);
  });

  test(`${name}: button labels stay readable on both gradient ends`, () => {
    for (const [fg, bg] of [
      ["--on-accent", "--accent"],
      ["--on-accent", "--accent-hi"],
      ["--on-danger", "--danger"],
    ]) {
      const r = ratio(tokens[fg], tokens[bg]);
      assert.ok(r >= 4.5, `${name} ${fg} on ${bg} = ${r.toFixed(2)}:1`);
    }
  });

  test(`${name}: the tertiary token stays visually distinct from the secondary one`, () => {
    const d2 = luminance(tokens["--text-2"]);
    const d3 = luminance(tokens["--text-3"]);
    assert.ok(Math.abs(d2 - d3) > 0.02,
      `${name}: --text-2 and --text-3 are too close (${d2.toFixed(3)} vs ${d3.toFixed(3)})`);
  });
}
