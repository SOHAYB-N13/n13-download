// Contrast guard for all eight application themes.
//
// Every text token is checked against every surface it can land on, including
// the translucent input/hover/active surfaces.  Semantic foregrounds are also
// checked against their own soft backgrounds, and filled-button labels against
// both ends of their gradient.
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

function parseColor(value) {
  const text = value.trim();
  if (text.startsWith("#")) {
    let hex = text.slice(1);
    if (hex.length === 3) hex = hex.split("").map((c) => c + c).join("");
    return {
      r: parseInt(hex.slice(0, 2), 16),
      g: parseInt(hex.slice(2, 4), 16),
      b: parseInt(hex.slice(4, 6), 16),
      a: 1,
    };
  }
  const m = text.match(/^rgba?\(([^)]+)\)$/i);
  assert.ok(m, `unrecognised colour ${value}`);
  const parts = m[1].split(",").map((part) => part.trim());
  return {
    r: Number(parts[0]),
    g: Number(parts[1]),
    b: Number(parts[2]),
    a: parts.length > 3 ? Number(parts[3]) : 1,
  };
}

/** Pull colour declarations out of one rule block. */
function block(selector) {
  const start = src.indexOf(selector);
  assert.notEqual(start, -1, `missing rule ${selector}`);
  const open = src.indexOf("{", start);
  const close = src.indexOf("}", open);
  const body = src.slice(open + 1, close);
  const out = {};
  for (const m of body.matchAll(/(--[\w-]+)\s*:\s*(#[0-9A-Fa-f]{3,8}|rgba?\([^)]*\))\s*;/g)) {
    out[m[1]] = parseColor(m[2]);
  }
  return out;
}

function composite(fg, bg) {
  return {
    r: fg.r * fg.a + bg.r * (1 - fg.a),
    g: fg.g * fg.a + bg.g * (1 - fg.a),
    b: fg.b * fg.a + bg.b * (1 - fg.a),
    a: 1,
  };
}

function luminance(color) {
  const ch = [color.r, color.g, color.b].map((value) => value / 255);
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
const SEMANTIC_PAIRS = [
  ["--success", "--success-soft"],
  ["--warning", "--warning-soft"],
  ["--danger", "--danger-soft"],
  ["--info", "--info-soft"],
  ["--violet", "--violet-soft"],
  ["--accent-text", "--accent-soft"],
];
const BUTTON_PAIRS = [
  ["--on-accent", "--accent"],
  ["--on-accent", "--accent-hi"],
  ["--on-danger", "--danger"],
];

test("the registry and the stylesheet define the same eight themes", () => {
  assert.deepEqual(registryIds, IDS);
});

for (const [name, tokens] of Object.entries(THEMES)) {
  test(`${name}: every text token clears 4.5:1 on every surface`, () => {
    const required = [
      ...FOREGROUNDS, ...SURFACES,
      "--bg-input", "--bg-hover", "--bg-active",
      "--on-accent", "--on-danger", "--accent", "--accent-hi",
      ...SEMANTIC_PAIRS.flat(),
    ];
    for (const token of required) {
      assert.ok(tokens[token], `${name} is missing ${token}`);
    }

    const surfaces = Object.fromEntries(SURFACES.map((token) => [token, tokens[token]]));
    surfaces["--bg-input"] = composite(tokens["--bg-input"], tokens["--bg-card"]);
    surfaces["--bg-hover"] = composite(tokens["--bg-hover"], tokens["--bg-card"]);
    surfaces["--bg-active"] = composite(tokens["--bg-active"], tokens["--bg-card"]);

    const failures = [];
    for (const fg of FOREGROUNDS) {
      for (const [bgName, bg] of Object.entries(surfaces)) {
        const r = ratio(tokens[fg], bg);
        if (r < 4.5) failures.push(`${fg} on ${bgName} = ${r.toFixed(2)}:1`);
      }
    }
    assert.deepEqual(failures, [], `${name} contrast below AA:\n  ${failures.join("\n  ")}`);
  });

  test(`${name}: semantic text clears 4.5:1 on its own soft background`, () => {
    const failures = [];
    for (const [fg, soft] of SEMANTIC_PAIRS) {
      const bg = composite(tokens[soft], tokens["--bg-card"]);
      const r = ratio(tokens[fg], bg);
      if (r < 4.5) failures.push(`${fg} on ${soft} = ${r.toFixed(2)}:1`);
    }
    assert.deepEqual(failures, [], `${name} soft-background contrast below AA:\n  ${failures.join("\n  ")}`);
  });

  test(`${name}: button labels stay readable on both gradient ends`, () => {
    for (const [fg, bg] of BUTTON_PAIRS) {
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
