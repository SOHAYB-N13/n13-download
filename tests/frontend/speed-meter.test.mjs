// The speed meter is driven by the real live task speeds only.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import assert from "node:assert/strict";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const JS = path.resolve(__dirname, "../../ui/frontend/js");

globalThis.window = globalThis;
globalThis.document = { createElement: () => ({ innerHTML: "" }), querySelectorAll: () => [] };
globalThis.I18N = { t: (k, f) => (f !== undefined ? f : k), fmt: (k, v, f) => f };
globalThis.API = { logJs() {} };
globalThis.Components = {};
globalThis.Utils = {};
globalThis.console = console;

const _fx = (0, eval)(fs.readFileSync(path.join(JS, "components/empty-state.js"), "utf8") + "\n;({ VisualFX, SpeedFlowFX })");
const VisualFX = _fx.VisualFX;
const SpeedFlowFX = _fx.SpeedFlowFX;
const RuntimeStatus = (0, eval)(fs.readFileSync(path.join(JS, "features/downloads/runtime-status.js"), "utf8") + "\n;RuntimeStatus");

function meterElement() {
  return {
    props: {},
    dataset: {},
    style: {
      setProperty(key, value) { this.root.props[key] = value; },
      root: null,
    },
  };
}
function makeEl() {
  const el = meterElement();
  el.style.root = el;
  return el;
}

test("speedMeter paints high-precision ratio, flow energy and state, and redraw reapplies it", () => {
  const el = makeEl();
  const meter = VisualFX.speedMeter(el);
  meter.set(0.5, "live");
  assert.equal(el.props["--speed-ratio"], "0.50000000");
  assert.equal(el.props["--flow-energy"], Math.pow(0.5, 0.80).toFixed(6));
  assert.equal(el.props["--speed-response"], "0.0000");
  assert.equal(el.dataset.state, "live");
  meter.set(2.5, "live");
  assert.equal(el.props["--speed-ratio"], "1.00000000");
  assert.equal(el.props["--flow-energy"], "1.000000");
  meter.set(-1, "idle");
  assert.equal(el.props["--speed-ratio"], "0.00000000");
  assert.equal(el.props["--flow-energy"], "0.000000");
  assert.equal(el.dataset.state, "idle");
  meter.set(0, "paused");
  assert.equal(el.dataset.state, "paused");
  assert.equal(el.props["--flow-energy"], "0.000000");
  el.props["--speed-ratio"] = "stale";
  meter.redraw();
  assert.equal(el.props["--speed-ratio"], "0.00000000");
});

test("small real speed deltas (~1 KB/s) produce a continuous fine response with no dead zone", () => {
  const el = makeEl();
  const meter = VisualFX.speedMeter(el);
  const base = 4 * 1024 * 1024;
  meter.set(RuntimeStatus.speedToRatio(base), "live", base);
  assert.equal(el.props["--speed-response"], "0.0000");
  const up = base + 1024;
  meter.set(RuntimeStatus.speedToRatio(up), "live", up);
  const upResp = Number(el.props["--speed-response"]);
  assert.ok(upResp > 0.2 && upResp < 0.3, `1 KB/s rise response was ${upResp}`);
  meter.set(RuntimeStatus.speedToRatio(base), "live", base);
  const downResp = Number(el.props["--speed-response"]);
  assert.ok(downResp < -0.2 && downResp > -0.3, `1 KB/s drop response was ${downResp}`);
  // isolated 1-byte changes stay non-zero yet subtle
  meter.set(RuntimeStatus.speedToRatio(base + 1), "live", base + 1);
  const tiny = Number(el.props["--speed-response"]);
  assert.ok(tiny > 0 && tiny < 0.01);
});

test("liveTotalSpeed sums only tasks actually downloading", () => {
  const app = {
    state: {
      downloads: {
        a: { state: "Downloading", speed_bps: 100 },
        b: { state: "Downloading", speed_bps: 50 },
        c: { state: "Paused", speed_bps: 999 },
        d: { state: "Queued", speed_bps: 999 },
        e: { state: "Complete", speed_bps: 999 },
      },
    },
  };
  assert.equal(RuntimeStatus.liveTotalSpeed(app), 150);
});

test("speed mapping uses absolute log scale, not session peak or speed limit", () => {
  const ratio = (bps) => RuntimeStatus.speedToRatio(bps);
  assert.equal(ratio(0), 0);
  assert.ok(ratio(64 * 1024) > 0.05 && ratio(64 * 1024) < 0.15);
  assert.ok(ratio(1 * 1024 * 1024) > 0.25 && ratio(1 * 1024 * 1024) < 0.45);
  assert.ok(ratio(10 * 1024 * 1024) > 0.5 && ratio(10 * 1024 * 1024) < 0.7);
  assert.ok(ratio(100 * 1024 * 1024) > 0.8 && ratio(100 * 1024 * 1024) < 0.95);
  assert.ok(ratio(256 * 1024 * 1024) <= 1);
  assert.ok(ratio(2 * 1024 * 1024) > ratio(200 * 1024));
  assert.ok(ratio(50 * 1024 * 1024) > ratio(5 * 1024 * 1024));
});

test("updateSpeedMeters derives the visual ratio only from real bps", () => {
  const sideEl = makeEl();
  const dashEl = makeEl();
  const app = {
    state: { settings: { max_speed_bps: 0 } },
    _peakSpeedBps: 200,
    _sideSpark: VisualFX.speedMeter(sideEl),
    _spark: VisualFX.speedMeter(dashEl),
  };
  const bps = 4 * 1024 * 1024;
  RuntimeStatus.updateSpeedMeters(app, bps, "live");
  const expected = RuntimeStatus.speedToRatio(bps).toFixed(8);
  assert.equal(sideEl.props["--speed-ratio"], expected);
  assert.equal(dashEl.props["--speed-ratio"], expected);
  assert.equal(sideEl.dataset.state, "live");

  const before = sideEl.props["--speed-ratio"];
  app._peakSpeedBps = 900 * 1024 * 1024;
  app.state.settings.max_speed_bps = 1000;
  RuntimeStatus.updateSpeedMeters(app, bps, "live");
  assert.equal(sideEl.props["--speed-ratio"], before);

  RuntimeStatus.updateSpeedMeters(app, 0, "idle");
  assert.equal(sideEl.props["--speed-ratio"], "0.00000000");
  assert.equal(sideEl.dataset.state, "idle");

  // raw bps is forwarded to both visualizations for fine response
  const seen = [];
  app._sideSpark = { set: (...args) => seen.push(args) };
  app._spark = { set: (...args) => seen.push(args) };
  RuntimeStatus.updateSpeedMeters(app, 5 * 1024 * 1024 + 1024, "live");
  assert.equal(seen.length, 2);
  assert.equal(seen[0][2], 5 * 1024 * 1024 + 1024);
  assert.equal(seen[1][2], 5 * 1024 * 1024 + 1024);
});

test("the rAF loop advances purely from frame timestamps (60 Hz vs 120 Hz identical)", () => {
  const origRaf = globalThis.requestAnimationFrame;
  const origMeters = SpeedFlowFX.meters;
  const origKick = SpeedFlowFX.kick;
  const origRafId = SpeedFlowFX.raf;
  const origLastTs = SpeedFlowFX.lastTs;
  try {
    const advanceAt = (hz) => {
      let elapsed = 0;
      let frames = 0;
      let callback = null;
      SpeedFlowFX.meters = [{
        tick(dt) {
          elapsed += dt;
          frames += 1;
          return frames <= hz;
        },
      }];
      SpeedFlowFX.raf = 0;
      SpeedFlowFX.lastTs = 0;
      globalThis.requestAnimationFrame = (fn) => { callback = fn; return 1; };
      SpeedFlowFX.kick();
      let ts = 1000;
      while (callback) {
        const fn = callback;
        callback = null;
        fn(ts);
        ts += 1000 / hz;
      }
      return { elapsed, frames };
    };
    const at60 = advanceAt(60);
    const at120 = advanceAt(120);
    assert.equal(at60.frames, 61);
    assert.equal(at120.frames, 121);
    assert.ok(Math.abs(at60.elapsed - 1) < 1e-9, `60 Hz elapsed ${at60.elapsed}`);
    assert.ok(Math.abs(at120.elapsed - 1) < 1e-9, `120 Hz elapsed ${at120.elapsed}`);
  } finally {
    SpeedFlowFX.meters = origMeters;
    SpeedFlowFX.kick = origKick;
    SpeedFlowFX.raf = origRafId;
    SpeedFlowFX.lastTs = origLastTs;
    if (origRaf === undefined) delete globalThis.requestAnimationFrame;
    else globalThis.requestAnimationFrame = origRaf;
  }
});

test("the sidebar and dashboard use the shared data-flow viewport, not bars or orbs", () => {
  const html = fs.readFileSync(path.resolve(__dirname, "../../ui/frontend/index.html"), "utf8");
  assert.ok(html.includes('id="sideSpeedFlow"'));
  assert.ok(html.includes('id="dashSpeedFlow"'));
  assert.ok(!html.includes("sideSpeedOrb"));
  assert.ok(!html.includes("dashSpeedOrb"));
  assert.ok(!html.includes("sideSpeedSpark"));
  assert.ok(!html.includes("speed-meter-track"));
  assert.ok(!html.includes("speed-orb"));
  assert.ok((html.match(/class="speed-flow[ "]/g) || []).length >= 2);
  assert.ok((html.match(/class="speed-flow-canvas"/g) || []).length >= 2);
});
