/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Components: Empty states & visual effects
   ═══════════════════════════════════════════════════════════════════════════

   Shared presentation helpers that do not belong to any one feature:
   empty states, skeleton rows, the count-up animation, the data-flow speed
   visualization and the global ripple effect.

   Extracted verbatim from components.js (Phase 3).
   ═══════════════════════════════════════════════════════════════════════════ */

/* global Utils */

const EmptyStateUI = {
  emptyState({ icon = "download", title, desc = "", actionLabel = "", onAction = null, actions = null }) {
    const wrap = document.createElement("div");
    wrap.className = "empty";

    // `actions` (preferred) renders several one-click entry points so a brand
    // new user is never staring at a dead end.  `actionLabel`/`onAction` stay
    // supported for the simpler single-button callers.
    const list = actions && actions.length
      ? actions
      : (actionLabel ? [{ label: actionLabel, icon: "plus", primary: true, onClick: onAction }] : []);

    wrap.innerHTML = `
      <span class="empty-ico">${Utils.icon(icon, 30)}</span>
      <h3 class="empty-title">${Utils.escapeHtml(title)}</h3>
      ${desc ? `<p class="empty-desc">${Utils.escapeHtml(desc)}</p>` : ""}
      ${list.length ? `<div class="empty-actions">${list.map((a, i) => `
        <button class="btn ${a.primary ? "btn-primary" : "btn-ghost"} empty-btn" data-ei="${i}">
          ${Utils.icon(a.icon || "plus", 15)}${Utils.escapeHtml(a.label)}
        </button>`).join("")}</div>` : ""}`;

    Utils.$qa(".empty-btn", wrap).forEach((btn) => {
      const a = list[+btn.dataset.ei];
      if (a && typeof a.onClick === "function") btn.addEventListener("click", a.onClick);
    });
    return wrap;
  },

  skeletonRows(n = 4) {
    let html = "";
    for (let i = 0; i < n; i++) {
      html += `<div class="dl-row sk-row" aria-hidden="true">
        <div class="dl-ico"><span class="sk sk-box"></span></div>
        <div class="dl-main"><span class="sk sk-line w60"></span><span class="sk sk-line w35"></span></div>
        <div class="dl-progress"><span class="sk sk-bar"></span></div>
        <div class="dl-cell"><span class="sk sk-line w70"></span></div>
        <div class="dl-cell"><span class="sk sk-line w50"></span></div>
        <div class="dl-conn"><span class="sk sk-line w40"></span></div>
        <div class="dl-status"><span class="sk sk-pill"></span></div>
        <div class="dl-actions"><span class="sk sk-dot3"></span></div>
      </div>`;
    }
    return html;
  },
};

/* ── Living data-flow renderer used by the speed visualization ────────────
   A lightweight 2D canvas composition of independently moving translucent
   ribbons, depth planes, curved particle streams, dust motes, fast sparks and
   parallax.  Every visual property is derived from one smoothed/accelerated
   energy value driven by the real speed ratio from RuntimeStatus (which maps
   absolute bytes/sec logarithmically, never by session peak): flow velocity,
   ribbon deformation/turbulence, visible layer count, particle density,
   particle travel speed, brightness, trails, lighting and glow.  Idle, live
   and paused all remain continuously animated; reduced-motion uses a calmer,
   slower variant rather than freezing. Hidden canvases skip ticks. */
let _sfY = 0;
let _sfW = 0;

const SpeedFlowFX = {
  TAU: Math.PI * 2,
  // Ordered far -> near.  `threshold` progressively reveals extra depth
  // layers as speed energy grows; `dir` gives layers independent directions.
  // 18 ribbon strands in three depth planes: 5 soft background veils,
  // 6 mid-ground silk ribbons and 7 fine foreground light filaments.
  // `depth` selects the layered render treatment, `threshold` lets the last
  // high-energy strands emerge progressively with real speed.
  RIBBONS: [
    // ── Background: broad, soft, slow atmospheric silk ───────────────────
    { base: 0.48, slope: -0.14, amp: 0.205, freq: 0.36, phase: 0.08, speed: 0.28, dir: 1, width: 0.440, alpha: 0.16, tone: 0, threshold: 0.00, turb: 0.50, depth: 0 },
    { base: 0.64, slope: 0.12, amp: 0.180, freq: 0.46, phase: 0.57, speed: 0.35, dir: -1, width: 0.380, alpha: 0.14, tone: 1, threshold: 0.00, turb: 0.55, depth: 0 },
    { base: 0.36, slope: -0.16, amp: 0.195, freq: 0.40, phase: 0.83, speed: 0.25, dir: 1, width: 0.320, alpha: 0.18, tone: 2, threshold: 0.00, turb: 0.50, depth: 0 },
    { base: 0.60, slope: 0.10, amp: 0.170, freq: 0.54, phase: 0.31, speed: 0.33, dir: -1, width: 0.270, alpha: 0.15, tone: 1, threshold: 0.00, turb: 0.65, depth: 0 },
    { base: 0.44, slope: -0.22, amp: 0.180, freq: 0.64, phase: 0.72, speed: 0.40, dir: 1, width: 0.200, alpha: 0.19, tone: 0, threshold: 0.00, turb: 0.60, depth: 0 },
    // ── Mid-ground: translucent silk ribbons with inner sheen ────────────
    { base: 0.45, slope: -0.12, amp: 0.170, freq: 0.62, phase: 0.22, speed: 0.52, dir: 1, width: 0.200, alpha: 0.30, tone: 2, threshold: 0.00, turb: 0.80, depth: 1 },
    { base: 0.63, slope: -0.20, amp: 0.150, freq: 0.70, phase: 0.78, speed: 0.60, dir: 1, width: 0.162, alpha: 0.33, tone: 3, threshold: 0.00, turb: 0.90, depth: 1 },
    { base: 0.34, slope: -0.24, amp: 0.145, freq: 0.78, phase: 0.14, speed: 0.66, dir: 1, width: 0.130, alpha: 0.37, tone: 1, threshold: 0.00, turb: 0.95, depth: 1 },
    { base: 0.55, slope: 0.11, amp: 0.175, freq: 0.50, phase: 0.47, speed: 0.44, dir: -1, width: 0.220, alpha: 0.25, tone: 0, threshold: 0.00, turb: 0.70, depth: 1 },
    { base: 0.44, slope: -0.26, amp: 0.125, freq: 0.88, phase: 0.63, speed: 0.72, dir: 1, width: 0.102, alpha: 0.40, tone: 2, threshold: 0.00, turb: 1.05, depth: 1 },
    { base: 0.72, slope: -0.18, amp: 0.115, freq: 0.84, phase: 0.36, speed: 0.70, dir: 1, width: 0.078, alpha: 0.44, tone: 3, threshold: 0.00, turb: 1.05, depth: 1 },
    // ── Foreground: fine luminous filaments, some riding larger ribbons ──
    { base: 0.655, slope: -0.20, amp: 0.142, freq: 0.722, phase: 0.87, speed: 0.624, dir: 1, width: 0.048, alpha: 0.50, tone: 4, threshold: 0.00, turb: 1.00, depth: 2 },
    { base: 0.500, slope: -0.12, amp: 0.158, freq: 0.651, phase: 0.36, speed: 0.562, dir: 1, width: 0.040, alpha: 0.46, tone: 5, threshold: 0.00, turb: 1.05, depth: 2 },
    { base: 0.455, slope: -0.14, amp: 0.188, freq: 0.400, phase: 0.20, speed: 0.340, dir: 1, width: 0.036, alpha: 0.46, tone: 3, threshold: 0.00, turb: 0.95, depth: 2 },
    { base: 0.340, slope: -0.20, amp: 0.165, freq: 0.92, phase: 0.51, speed: 0.80, dir: 1, width: 0.032, alpha: 0.50, tone: 4, threshold: 0.00, turb: 1.10, depth: 2 },
    { base: 0.760, slope: -0.22, amp: 0.140, freq: 1.02, phase: 0.68, speed: 0.86, dir: 1, width: 0.024, alpha: 0.56, tone: 5, threshold: 0.05, turb: 1.15, depth: 2 },
    { base: 0.260, slope: -0.18, amp: 0.120, freq: 0.96, phase: 0.05, speed: 0.78, dir: -1, width: 0.018, alpha: 0.62, tone: 3, threshold: 0.20, turb: 1.15, depth: 2 },
    { base: 0.580, slope: -0.28, amp: 0.150, freq: 1.08, phase: 0.58, speed: 0.92, dir: 1, width: 0.013, alpha: 0.68, tone: 5, threshold: 0.34, turb: 1.20, depth: 2 },
  ],
  meters: [],
  raf: 0,
  lastTs: 0,
  particles: null,

  buildParticles() {
    if (this.particles) return this.particles;
    let seed = 0x13f0a7;
    const rnd = () => {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      return seed / 4294967296;
    };
    const list = [];
    // Small, sparse accents: the ribbons remain the primary visual.
    for (let i = 0; i < 22; i++) {
      const birth = ((i + 0.5) / 22) * 0.92;
      const kindRoll = i % 8;
      const kind = kindRoll === 0 ? "dust" : (kindRoll === 4 ? "spark" : "stream");
      const particleBirth = kind === "spark"
        ? Math.min(0.95, 0.24 + birth * 0.72)
        : (kind === "dust" ? birth * 0.65 : birth);
      const candidates = [];
      for (let l = 0; l < this.RIBBONS.length; l++) {
        if (this.RIBBONS[l].threshold <= particleBirth + 0.10) candidates.push(l);
      }
      const lane = candidates.length
        ? candidates[(i + Math.floor(rnd() * candidates.length)) % candidates.length]
        : 0;
      list.push({
        index: i,
        kind,
        lane,
        birth: particleBirth,
        offset: rnd(),
        speed: (kind === "dust" ? 0.34 : (kind === "spark" ? 0.88 : 0.55)) + rnd() * 0.50,
        lateral: rnd() * 2 - 1,
        size: kind === "dust"
          ? 0.62 + rnd() * 0.42
          : (kind === "spark" ? 0.42 + rnd() * 0.30 : 0.46 + Math.pow(rnd(), 2) * 0.55),
        alpha: 0.42 + rnd() * 0.48,
        twinkle: rnd() * this.TAU,
      });
    }
    this.particles = list;
    return list;
  },

  parseColor(value, fallback) {
    const text = String(value || "").trim();
    let m = text.match(/^#([0-9a-f]{3,8})$/i);
    if (m) {
      let h = m[1];
      if (h.length === 3 || h.length === 4) h = h.split("").map((c) => c + c).join("");
      return {
        r: parseInt(h.slice(0, 2), 16),
        g: parseInt(h.slice(2, 4), 16),
        b: parseInt(h.slice(4, 6), 16),
      };
    }
    m = text.match(/^rgba?\(([^)]+)\)$/i);
    if (m) {
      const parts = m[1].split(/[,/\s]+/).filter(Boolean).map(Number);
      if (parts.length >= 3 && parts.slice(0, 3).every(Number.isFinite)) {
        return { r: parts[0], g: parts[1], b: parts[2] };
      }
    }
    return fallback || { r: 196, g: 43, b: 63 };
  },

  rgba(color, alpha) {
    const a = Math.max(0, Math.min(1, Number(alpha) || 0));
    return `rgba(${Math.round(color.r)},${Math.round(color.g)},${Math.round(color.b)},${a.toFixed(3)})`;
  },

  mix(a, b, t) {
    const k = Math.max(0, Math.min(1, t));
    return {
      r: a.r + (b.r - a.r) * k,
      g: a.g + (b.g - a.g) * k,
      b: a.b + (b.b - a.b) * k,
    };
  },

  clamp01(v) {
    return Math.max(0, Math.min(1, Number(v) || 0));
  },

  smoothstep(a, b, x) {
    if (b <= a) return x >= b ? 1 : 0;
    const t = this.clamp01((x - a) / (b - a));
    return t * t * (3 - 2 * t);
  },

  readPalette(el) {
    const fallback = {
      accent: { r: 196, g: 43, b: 63 },
      accentHi: { r: 209, g: 63, b: 82 },
      warning: { r: 229, g: 181, b: 103 },
      info: { r: 124, g: 199, b: 245 },
      violet: { r: 182, g: 156, b: 245 },
      text: { r: 246, g: 241, b: 242 },
      text3: { r: 160, g: 142, b: 146 },
      bg: { r: 11, g: 10, b: 11 },
      light: false,
    };
    if (typeof getComputedStyle !== "function" || !el) return fallback;
    let cs;
    try { cs = getComputedStyle(el); } catch { return fallback; }
    const get = (name, fb) => {
      const v = cs.getPropertyValue(name);
      return (v && v.trim()) || fb;
    };
    const bg = this.parseColor(get("--bg-app", "#0B0A0B"), fallback.bg);
    const mode = typeof document !== "undefined" && document.documentElement
      && document.documentElement.dataset
      ? document.documentElement.dataset.themeMode
      : "";
    const luma = bg.r * 0.299 + bg.g * 0.587 + bg.b * 0.114;
    return {
      accent: this.parseColor(get("--accent", "#C42B3F"), fallback.accent),
      accentHi: this.parseColor(get("--accent-hi", "#D13F52"), fallback.accentHi),
      warning: this.parseColor(get("--warning", "#E5B567"), fallback.warning),
      info: this.parseColor(get("--info", "#7CC7F5"), fallback.info),
      violet: this.parseColor(get("--violet", "#B69CF5"), fallback.violet),
      text: this.parseColor(get("--text-1", "#F6F1F2"), fallback.text),
      text3: this.parseColor(get("--text-3", "#A08E92"), fallback.text3),
      bg,
      light: mode === "light" || luma > 150,
    };
  },

  themeFor(pal, state, light) {
    const white = { r: 255, g: 255, b: 255 };
    const black = { r: 0, g: 0, b: 0 };
    const mix = (a, b, t) => this.mix(a, b, t);
    if (state === "paused") {
      const base = pal.warning;
      const ribbons = light
        ? [
            mix(base, pal.bg, 0.66),
            mix(base, pal.bg, 0.46),
            mix(base, pal.bg, 0.24),
            mix(base, black, 0.10),
            base,
            mix(base, black, 0.24),
          ]
        : [
            mix(base, pal.bg, 0.42),
            mix(base, pal.bg, 0.24),
            mix(base, pal.bg, 0.08),
            mix(base, white, 0.16),
            mix(base, white, 0.36),
            mix(base, white, 0.58),
          ];
      return {
        ribbons,
        core: light ? mix(base, black, 0.34) : mix(ribbons[5], white, 0.30),
        halo: base,
        aura: mix(base, pal.bg, light ? 0.15 : 0.08),
      };
    }
    if (state === "idle") {
      const muted = mix(pal.accent, pal.text3, 0.62);
      const ribbons = light
        ? [
            mix(muted, pal.bg, 0.68),
            mix(muted, pal.bg, 0.54),
            mix(muted, pal.bg, 0.40),
            mix(muted, pal.bg, 0.26),
            mix(muted, black, 0.08),
            mix(muted, black, 0.22),
          ]
        : [
            mix(muted, pal.bg, 0.50),
            mix(muted, pal.bg, 0.36),
            mix(muted, pal.bg, 0.22),
            mix(muted, pal.bg, 0.10),
            mix(muted, pal.text, 0.08),
            mix(muted, pal.text, 0.24),
          ];
      return {
        ribbons,
        core: light ? mix(ribbons[4], black, 0.25) : mix(ribbons[4], pal.text, 0.30),
        halo: ribbons[3],
        aura: muted,
      };
    }
    if (light) {
      const base = pal.accent;
      const hi = pal.accentHi;
      const cool = mix(pal.info, base, 0.24);
      const violet = mix(pal.violet, base, 0.28);
      return {
        ribbons: [
          mix(cool, pal.bg, 0.36),
          mix(violet, pal.bg, 0.42),
          mix(base, pal.bg, 0.32),
          mix(base, hi, 0.32),
          hi,
          mix(hi, black, 0.22),
        ],
        core: mix(hi, black, 0.34),
        halo: base,
        aura: mix(base, pal.info, 0.20),
      };
    }
    const base = pal.accent;
    const hi = pal.accentHi;
    const cool = mix(pal.info, base, 0.18);
    const violet = mix(pal.violet, base, 0.22);
    return {
      ribbons: [
        mix(cool, pal.bg, 0.12),
        mix(violet, pal.bg, 0.10),
        mix(cool, base, 0.35),
        mix(base, hi, 0.26),
        hi,
        mix(hi, white, 0.28),
      ],
      core: mix(mix(hi, white, 0.42), white, 0.22),
      halo: hi,
      aura: cool,
    };
  },

  fillDrive(d, state, energy) {
    const e = this.clamp01(energy);
    d.energy = e;
    d.amp = 0.50 + 0.68 * e;
    d.turb = 0.10 + 1.00 * Math.pow(e, 1.10);
    d.alpha = 0.44 + 0.56 * Math.pow(e, 0.75);
    d.particleAlpha = 0.28 + 0.55 * e;
    d.particleSize = 0.76 + 0.50 * e;
    d.trail = 0.20 + 0.55 * Math.pow(e, 1.05);
    d.glow = 0.04 + 0.14 * e;
    d.shimmer = 0.22 + 0.66 * e;
    d.widthTurb = 0.10 + 0.58 * Math.pow(e, 1.15);
    d.micro = 0;
    if (state === "paused") {
      d.amp *= 0.92;
      d.turb *= 0.84;
      d.alpha *= 0.90;
      d.particleAlpha *= 0.82;
      d.trail *= 0.80;
      d.shimmer *= 0.84;
      d.glow *= 0.88;
    }
    return d;
  },

  driveParams(state, energy) {
    return this.fillDrive({}, state, energy);
  },

  layerFactor(spec, energy) {
    if (spec.threshold <= 0) return 1;
    return this.smoothstep(spec.threshold, spec.threshold + 0.08, energy);
  },

  clampSigned(v, limit) {
    const lim = Math.abs(Number(limit) || 1);
    return Math.max(-lim, Math.min(lim, Number(v) || 0));
  },

  sampleInto(spec, x, phase, H, drive) {
    const dirPhase = phase * spec.speed * spec.dir;
    const depth = spec.depth || 1;
    // Non-uniform phase warp: folds breathe and stretch organically instead of
    // repeating as rigid parallel sine bands.
    const warpAmp = depth === 0 ? 0.100 : (depth === 2 ? 0.075 : 0.085);
    const warp = warpAmp * Math.sin((x * 0.64 + spec.phase + dirPhase * 0.23) * this.TAU)
      * (0.35 + 0.65 * drive.turb);
    const wx = x + warp;
    const w1 = Math.sin((wx * spec.freq + spec.phase - dirPhase) * this.TAU);
    const w2 = Math.sin((wx * spec.freq * 1.86 + spec.phase * 1.7 - dirPhase * 1.30 + 0.21) * this.TAU);
    const w3 = Math.sin((wx * spec.freq * 2.95 + spec.phase * 2.3 + dirPhase * 0.80) * this.TAU);
    const harm = w1 * 0.64 + w2 * 0.25 + w3 * (spec.turb * drive.turb * 0.18);
    const breathe = Math.sin((spec.phase * 0.37 + dirPhase * 0.18) * this.TAU)
      * 0.016 * (0.35 + 0.65 * drive.energy);
    const y = H * (spec.base + spec.slope * (x - 0.5) + breathe + spec.amp * drive.amp * harm);
    const twistBase = depth === 0 ? 0.70 : (depth === 2 ? 0.46 : 0.58);
    const twist = twistBase + (1 - twistBase) * Math.sin(
      (x * (0.72 + spec.turb * 0.28) + spec.phase * 0.9 - dirPhase * 0.62) * this.TAU
    );
    const foldAmp = depth === 0 ? 0.38 : (depth === 2 ? 0.60 : 0.52);
    const fold = 1 + drive.widthTurb * spec.turb * foldAmp * Math.sin(
      (x * spec.freq * 2.55 + spec.phase * 1.3 - dirPhase * 1.15) * this.TAU
    );
    const edge = 0.52 + 0.48 * Math.sin(Math.PI * this.clamp01(x));
    _sfY = y;
    _sfW = spec.width * H * twist * fold * edge;
  },

  fillRibbonPoints(spec, W, H, phase, drive, buf) {
    const steps = spec.depth === 0 ? 24 : 28;
    const centers = buf.centers;
    const widths = buf.widths;
    buf.steps = steps;
    for (let k = 0; k <= steps; k++) {
      this.sampleInto(spec, k / steps, phase, H, drive);
      centers[k] = _sfY;
      widths[k] = _sfW;
    }
  },

  traceBand(ctx, buf, W, widthScale, offsetY) {
    const steps = buf.steps;
    const centers = buf.centers;
    const widths = buf.widths;
    ctx.beginPath();
    for (let k = 0; k <= steps; k++) {
      const x = (k / steps) * W;
      const half = widths[k] * widthScale * 0.5;
      const cy = centers[k] + offsetY;
      if (k === 0) ctx.moveTo(x, cy - half);
      else ctx.lineTo(x, cy - half);
    }
    for (let k = steps; k >= 0; k--) {
      const x = (k / steps) * W;
      const half = widths[k] * widthScale * 0.5;
      const cy = centers[k] + offsetY;
      ctx.lineTo(x, cy + half);
    }
    ctx.closePath();
  },

  themeForMeter(meter, pal, state) {
    if (meter._theme && meter._themePalette === pal && meter._themeState === state) {
      return meter._theme;
    }
    const theme = this.themeFor(pal, state, pal.light);
    meter._theme = theme;
    meter._themePalette = pal;
    meter._themeState = state;
    this.ensureSprites(meter, theme);
    return theme;
  },

  prepareRibbonStyles(meter, W, theme, pal) {
    if (meter._styles && meter._stylesW === W && meter._stylesTheme === theme) {
      return meter._styles;
    }
    const white = { r: 255, g: 255, b: 255 };
    const black = { r: 0, g: 0, b: 0 };
    const styles = this.RIBBONS.map((spec) => {
      const color = theme.ribbons[spec.tone] || theme.ribbons[2];
      const lightTint = pal.light
        ? this.mix(color, black, 0.10)
        : this.mix(color, white, 0.30);
      const g = meter.ctx.createLinearGradient(0, 0, W, 0);
      g.addColorStop(0, this.rgba(color, 0));
      g.addColorStop(0.10, this.rgba(color, 0.34));
      g.addColorStop(0.38, this.rgba(color, 0.78));
      g.addColorStop(0.64, this.rgba(lightTint, 1));
      g.addColorStop(0.88, this.rgba(color, 0.54));
      g.addColorStop(1, this.rgba(color, 0));
      const sheen = pal.light
        ? this.mix(lightTint, white, 0.14)
        : this.mix(lightTint, white, 0.34);
      const gs = meter.ctx.createLinearGradient(0, 0, W, 0);
      gs.addColorStop(0, this.rgba(sheen, 0));
      gs.addColorStop(0.22, this.rgba(sheen, 0.20));
      gs.addColorStop(0.52, this.rgba(sheen, 0.60));
      gs.addColorStop(0.82, this.rgba(sheen, 0.18));
      gs.addColorStop(1, this.rgba(sheen, 0));
      const coreTint = pal.light
        ? this.mix(lightTint, black, 0.08)
        : this.mix(lightTint, white, 0.45);
      const gc = meter.ctx.createLinearGradient(0, 0, W, 0);
      gc.addColorStop(0, this.rgba(coreTint, 0));
      gc.addColorStop(0.24, this.rgba(coreTint, 0.18));
      gc.addColorStop(0.52, this.rgba(coreTint, 0.72));
      gc.addColorStop(0.80, this.rgba(coreTint, 0.18));
      gc.addColorStop(1, this.rgba(coreTint, 0));
      const trailTone = pal.light ? color : this.mix(color, white, 0.18);
      return {
        veil: this.rgba(color, 1),
        main: g,
        sheen: gs,
        core: gc,
        trail: this.rgba(trailTone, 1),
      };
    });
    meter._styles = styles;
    meter._stylesW = W;
    meter._stylesTheme = theme;
    return styles;
  },

  drawRibbon(ctx, style, spec, buf, W, H, phase, drive, alphaMul) {
    const alpha = Math.min(1, spec.alpha * alphaMul);
    if (alpha <= 0.015) return;
    const depth = spec.depth || 1;
    if (depth === 0) {
      // Background atmosphere: stacked broad translucent bands soften the
      // silhouette like depth-of-field without canvas blur filters.
      this.traceBand(ctx, buf, W, 2.6, 0);
      ctx.globalAlpha = alpha * 0.28;
      ctx.fillStyle = style.veil;
      ctx.fill();
      this.traceBand(ctx, buf, W, 1.55, 0);
      ctx.globalAlpha = alpha * 0.36;
      ctx.fillStyle = style.main;
      ctx.fill();
      this.traceBand(ctx, buf, W, 1.0, 0);
      ctx.globalAlpha = alpha * 0.72;
      ctx.fillStyle = style.main;
      ctx.fill();
      const pulse = 0.70 + 0.30 * Math.sin((phase * 0.65 + spec.phase * 2.1) * this.TAU);
      this.traceBand(ctx, buf, W, 0.48, -spec.width * H * 0.11);
      ctx.globalAlpha = alpha * 0.40 * pulse;
      ctx.fillStyle = style.sheen;
      ctx.fill();
    } else if (depth === 1) {
      // Mid-ground silk: soft halo, translucent body, drifting inner sheen.
      this.traceBand(ctx, buf, W, 1.95, 0);
      ctx.globalAlpha = alpha * 0.18;
      ctx.fillStyle = style.veil;
      ctx.fill();
      this.traceBand(ctx, buf, W, 1, 0);
      ctx.globalAlpha = alpha;
      ctx.fillStyle = style.main;
      ctx.fill();
      const pulse = 0.70 + 0.30 * Math.sin((phase * 1.02 + spec.phase * 2.1) * this.TAU);
      this.traceBand(ctx, buf, W, 0.28, -spec.width * H * 0.14);
      ctx.globalAlpha = alpha * pulse;
      ctx.fillStyle = style.sheen;
      ctx.fill();
    } else {
      // Foreground light filaments: crisp core and delicate moving highlight.
      this.traceBand(ctx, buf, W, 1.7, 0);
      ctx.globalAlpha = alpha * 0.14;
      ctx.fillStyle = style.veil;
      ctx.fill();
      this.traceBand(ctx, buf, W, 1, 0);
      ctx.globalAlpha = alpha;
      ctx.fillStyle = style.main;
      ctx.fill();
      const pulse = 0.68 + 0.32 * Math.sin((phase * 1.08 + spec.phase * 2.1) * this.TAU);
      this.traceBand(ctx, buf, W, 0.20, -spec.width * H * 0.11);
      ctx.globalAlpha = alpha * (0.55 + 0.35 * pulse);
      ctx.fillStyle = style.sheen;
      ctx.fill();
      this.traceBand(ctx, buf, W, 0.085, -spec.width * H * 0.05);
      ctx.globalAlpha = alpha * (0.35 + 0.30 * pulse);
      ctx.fillStyle = style.core;
      ctx.fill();
    }
    ctx.globalAlpha = 1;
  },

  ensureSprites(meter, theme) {
    const key = [
      theme.core.r, theme.core.g, theme.core.b,
      theme.halo.r, theme.halo.g, theme.halo.b,
      theme.aura.r, theme.aura.g, theme.aura.b,
    ].concat(theme.ribbons.map((c) => `${c.r},${c.g},${c.b}`)).join(",");
    if (meter._spriteKey === key) return;
    const make = (size, stops) => {
      const c = document.createElement("canvas");
      c.width = c.height = size;
      const x = c.getContext("2d");
      if (!x) return null;
      const g = x.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
      for (const [pos, col, a] of stops) g.addColorStop(pos, this.rgba(col, a));
      x.fillStyle = g;
      x.fillRect(0, 0, size, size);
      return c;
    };
    meter._particleSprites = theme.ribbons.map((tone) => make(64, [
      [0, theme.core, 1],
      [0.15, theme.core, 0.95],
      [0.33, tone, 0.46],
      [0.60, tone, 0.14],
      [1, tone, 0],
    ]));
    meter._dustSprites = theme.ribbons.map((tone) => make(64, [
      [0, tone, 0.32],
      [0.42, tone, 0.13],
      [1, tone, 0],
    ]));
    meter._auraSprite = make(128, [
      [0, theme.aura, 0.55],
      [0.46, theme.halo, 0.20],
      [1, theme.halo, 0],
    ]);
    if (!meter._sweepSprite) {
      const sweep = document.createElement("canvas");
      sweep.width = 128;
      sweep.height = 16;
      const sx = sweep.getContext("2d");
      if (sx) {
        const g = sx.createLinearGradient(0, 0, 128, 0);
        g.addColorStop(0, "rgba(255,255,255,0)");
        g.addColorStop(0.45, "rgba(255,255,255,1)");
        g.addColorStop(1, "rgba(255,255,255,0)");
        sx.fillStyle = g;
        sx.fillRect(0, 0, 128, 16);
        meter._sweepSprite = sweep;
      }
    }
    meter._spriteKey = key;
  },

  particleShow(p, params, layer) {
    if (layer <= 0.01) return 0;
    // Sparse secondary accents even at idle/paused; density grows with energy.
    return this.smoothstep(p.birth, p.birth + 0.10, params.energy) * layer;
  },

  drawParticle(ctx, meter, p, spec, W, H, phase, params, state, theme, pal, isDust, styles) {
    const layer = this.layerFactor(spec, params.energy);
    const show = this.particleShow(p, params, layer);
    if (show <= 0.01) return;
    const micro = params.micro || 0;
    const speedFactor = p.kind === "spark" ? 1.18 : (p.kind === "dust" ? 0.42 : 1);
    const travel = (((p.offset + phase * spec.dir * p.speed * speedFactor) % 1) + 1) % 1;
    const x = -0.05 + travel * 1.10;
    const edgeIn = this.smoothstep(0, 0.12, x + 0.05);
    const edgeOut = this.smoothstep(0, 0.14, 1.05 - x);
    const edge = edgeIn * edgeOut;
    if (edge <= 0.01) return;
    this.sampleInto(spec, x, phase, H, params);
    const sw = _sfW;
    const wobbleAmp = H * 0.022 * (0.4 + 0.8 * params.energy) * (1 + micro * 0.35);
    const wobble = Math.sin((phase * 1.2 + p.twinkle) * this.TAU) * wobbleAmp;
    const y = _sfY + p.lateral * sw * 0.40 + wobble;
    const twinkle = 0.68 + 0.32 * Math.sin((phase * 1.6 + p.twinkle) * this.TAU + micro * 1.4);
    const kindMul = p.kind === "spark" ? 1.04 : (p.kind === "dust" ? 0.42 : 1);
    const alpha = Math.max(0, Math.min(1,
      p.alpha * params.particleAlpha * show * edge * twinkle * kindMul
    ));
    if (alpha <= 0.008) return;
    const basePx = p.size * (H / 50) * params.particleSize * (isDust ? 9.2 : 6.4) * (1 + micro * 0.08);
    const px = x * W;
    const dir = spec.dir;

    if (!isDust && state === "live" && params.trail > 0.05) {
      const trailLen = (p.kind === "spark" ? 0.042 : 0.022)
        * params.trail * (0.65 + 0.55 * p.speed) * (1 + micro * 0.12);
      const t1x = x - dir * trailLen * 0.5;
      const t2x = x - dir * trailLen;
      if (t1x > 0.01 && t1x < 0.99 && t2x > 0.01 && t2x < 0.99) {
        this.sampleInto(spec, t1x, phase, H, params);
        const y1 = _sfY + p.lateral * _sfW * 0.40 + wobble;
        this.sampleInto(spec, t2x, phase, H, params);
        const y2 = _sfY + p.lateral * _sfW * 0.40 + wobble;
        const st = styles && styles[spec.tone];
        ctx.strokeStyle = st ? st.trail : theme.halo;
        ctx.globalAlpha = alpha * 0.46;
        ctx.lineWidth = Math.max(0.6, basePx * 0.18);
        ctx.lineCap = "round";
        ctx.beginPath();
        ctx.moveTo(t2x * W, y2);
        ctx.lineTo(t1x * W, y1);
        ctx.lineTo(px, y);
        ctx.stroke();
      }
    }

    const sprite = isDust
      ? (meter._dustSprites && meter._dustSprites[spec.tone])
      : (meter._particleSprites && meter._particleSprites[spec.tone]);
    if (!sprite) return;
    ctx.globalAlpha = alpha;
    ctx.drawImage(sprite, px - basePx / 2, y - basePx / 2, basePx, basePx);
  },

  draw(meter, W, H, dpr, pal, state, drive, phase) {
    const ctx = meter.ctx;
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    const theme = this.themeForMeter(meter, pal, state);
    const styles = this.prepareRibbonStyles(meter, W, theme, pal);
    const bufs = meter._bufs || (meter._bufs = this.RIBBONS.map(() => ({
      steps: 32,
      centers: new Float32Array(33),
      widths: new Float32Array(33),
    })));
    const micro = drive.micro || 0;
    ctx.save();

    // Slow moving light pools behind the flow.
    const aura = meter._auraSprite;
    if (aura) {
      const drift = (phase * 0.42) % 1.6;
      const ax = -0.25 + drift * 0.85;
      const aSize = Math.max(W, H) * 1.18;
      const g = drive.glow;
      ctx.globalAlpha = Math.min(1, g * 3.2);
      ctx.drawImage(aura, ax * W - aSize * 0.25, H * 0.5 - aSize * 0.5, aSize, aSize);
      ctx.globalAlpha = Math.min(1, g * 2.2);
      ctx.drawImage(aura, W * 0.72 - aSize * 0.45, H * 0.35 - aSize * 0.45, aSize * 0.9, aSize * 0.9);
      ctx.globalAlpha = 1;
    }

    // Dust motes sit behind the ribbons for depth/parallax.
    const particles = this.buildParticles();
    ctx.globalCompositeOperation = pal.light ? "source-over" : "lighter";
    for (let i = 0; i < particles.length; i++) {
      const p = particles[i];
      if (p.kind !== "dust") continue;
      this.drawParticle(ctx, meter, p, this.RIBBONS[p.lane], W, H, phase, drive, state, theme, pal, true, styles);
    }

    // The ribbons themselves, far -> near.  Layered source-over transparency
    // keeps each silk strand's colour and depth without blowing out to white.
    ctx.globalCompositeOperation = "source-over";
    for (let i = 0; i < this.RIBBONS.length; i++) {
      const spec = this.RIBBONS[i];
      const layer = this.layerFactor(spec, drive.energy);
      if (layer <= 0.01) continue;
      const alphaMul = drive.alpha * layer;
      const buf = bufs[i];
      this.fillRibbonPoints(spec, W, H, phase, drive, buf);
      this.drawRibbon(ctx, styles[i], spec, buf, W, H, phase, drive, alphaMul);
    }

    // Moving light sweep clipped to the already-painted ribbons adds a
    // dynamic sheen without washing out the empty background.
    const sweepSpan = 0.58;
    const sweepX = ((((phase * 0.42 + 0.30 + micro * 0.05) % 1.0) + 1.0) % 1.0);
    const sweepAlpha = Math.max(0, Math.min(1, state === "live"
      ? (0.025 + 0.085 * drive.energy) * (1 + micro * 0.15)
      : (state === "paused" ? 0.012 : 0.014)));
    const sweepSprite = meter._sweepSprite;
    if (sweepSprite) {
      const sweep2 = (((phase * 0.26 + 0.62 + micro * 0.03) % 1.0) + 1.0) % 1.0;
      ctx.globalCompositeOperation = "source-atop";
      ctx.globalAlpha = sweepAlpha;
      ctx.drawImage(sweepSprite, (sweepX - sweepSpan * 0.5) * W, 0, sweepSpan * W, H);
      ctx.globalAlpha = sweepAlpha * 0.55;
      ctx.drawImage(sweepSprite, (sweep2 - sweepSpan * 0.36) * W, 0, sweepSpan * 0.72 * W, H);
      ctx.globalAlpha = 1;
    }

    // Stream particles and fast sparks travel along the ribbon curves.
    ctx.globalCompositeOperation = pal.light ? "source-over" : "lighter";
    for (let i = 0; i < particles.length; i++) {
      const p = particles[i];
      if (p.kind === "dust") continue;
      this.drawParticle(ctx, meter, p, this.RIBBONS[p.lane], W, H, phase, drive, state, theme, pal, false, styles);
    }
    ctx.globalAlpha = 1;
    ctx.globalCompositeOperation = "source-over";
    ctx.restore();
  },

  kick() {
    if (this.raf || typeof requestAnimationFrame !== "function" || !this.meters.length) return;
    this.raf = requestAnimationFrame((ts) => this.frame(ts));
  },

  frame(ts) {
    this.raf = 0;
    const dt = this.lastTs ? Math.min(0.05, Math.max(0, (ts - this.lastTs) / 1000)) : 0;
    this.lastTs = ts;
    let more = false;
    for (const m of this.meters) {
      let keep = false;
      try { keep = m.tick(dt); } catch { keep = false; }
      if (keep) more = true;
    }
    if (more) this.kick();
    else this.lastTs = 0;
  },

  attach(wrapper, canvas, getState) {
    let ctx = null;
    try { ctx = canvas.getContext("2d"); } catch { ctx = null; }
    if (!ctx) return null;
    let reduced = false;
    let media = null;
    if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
      media = window.matchMedia("(prefers-reduced-motion: reduce)");
      reduced = !!media.matches;
    }
    const meter = {
      el: wrapper,
      canvas,
      ctx,
      getState,
      palette: null,
      _spriteKey: "",
      _auraSprite: null,
      visible: true,
      _theme: null,
      _themePalette: null,
      _themeState: "",
      _styles: null,
      _stylesW: 0,
      _stylesTheme: null,
      _bufs: null,
      _drive: null,
      phase: 0.65,
      smoothEnergy: 0,
      momentum: 0,
      _pulse: 0,
      _bias: 0,
      microSignal: 0,
      _initialized: false,
      _mode: "idle",
      dirty: true,
      reduced,
      _w: 0,
      _h: 0,
      _dpr: 0,
      refreshTheme() {
        this.palette = null;
        this._spriteKey = "";
        this._theme = null;
        this._styles = null;
        this.dirty = true;
      },
      nudge(response) {
        const r = SpeedFlowFX.clampSigned(response, 1.5);
        if (!r) return;
        this._pulse = SpeedFlowFX.clampSigned(this._pulse + r * 0.9, 1.5);
        this._bias = SpeedFlowFX.clampSigned(this._bias + r * 0.03, 0.18);
        this.dirty = true;
        SpeedFlowFX.kick();
      },
      invalidate() {
        this.dirty = true;
        SpeedFlowFX.kick();
      },
      resize() {
        if (typeof this.canvas.getBoundingClientRect !== "function") return null;
        const rect = this.canvas.getBoundingClientRect();
        const W = rect.width;
        const H = rect.height;
        if (W < 4 || H < 4) return null;
        const dpr = Math.min(2, (typeof window !== "undefined" && window.devicePixelRatio) || 1);
        if (W !== this._w || H !== this._h || dpr !== this._dpr) {
          this._w = W;
          this._h = H;
          this._dpr = dpr;
          this.dirty = true;
          this.canvas.width = Math.max(1, Math.round(W * dpr));
          this.canvas.height = Math.max(1, Math.round(H * dpr));
        }
        return { W, H, dpr };
      },
      tick(dt) {
        if (!this.visible) return false;
        const st = this.getState();
        const state = st.state || "idle";
        const ratio = this.clampRatio(st.ratio);
        const size = this.resize();
        if (!size) return false;
        if (!this.palette) this.palette = SpeedFlowFX.readPalette(this.el);

        // Every state has a living baseline: idle breathes gently, paused is
        // even calmer, active speed drives a richer faster river.
        const target = state === "paused"
          ? 0.075
          : (state === "idle" ? 0.13 : 0.16 + 0.84 * Math.pow(ratio, 1.05));

        const first = !this._initialized;
        const prevMode = this._mode || state;
        if (first) {
          this._initialized = true;
          this.smoothEnergy = target;
          this._mode = state;
        }

        if (dt > 0) {
          const modeChanged = state !== prevMode;
          let tau;
          if (state === "live" && modeChanged) {
            // Immediate live onset from idle/paused.
            this.smoothEnergy = target;
            this.momentum = 0;
            this.microSignal = this._pulse;
            tau = 0;
          } else if (state === "live") {
            // Fast continuous interpolation between real speed samples.
            tau = target > this.smoothEnergy ? 0.028 : 0.045;
          } else {
            // Returning toward idle/paused eases down gradually, never stops.
            tau = 0.55;
          }
          if (tau > 0) {
            const prev = this.smoothEnergy;
            this.smoothEnergy += (target - this.smoothEnergy) * (1 - Math.exp(-dt / tau));
            const instVel = (this.smoothEnergy - prev) / dt;
            this.momentum += (instVel - this.momentum) * (1 - Math.exp(-dt / 0.12));
          }
          if (state !== "live") this.momentum *= Math.exp(-dt / 0.30);
          this._pulse *= Math.exp(-dt / 0.26);
          this._bias *= Math.exp(-dt / 4.0);
          this.microSignal += (this._pulse - this.microSignal) * (1 - Math.exp(-dt / 0.012));
          this._mode = state;
        } else {
          this._mode = state;
        }

        const calm = this.reduced;
        const micro = state === "live"
          ? SpeedFlowFX.clampSigned(this.microSignal + this._bias, 1) * (calm ? 0.4 : 1)
          : 0;
        const burst = state === "live"
          ? Math.max(-0.18, Math.min(0.24, this.momentum * 0.16)) * (calm ? 0.4 : 1)
          : 0;
        const driveEnergy = SpeedFlowFX.clamp01(this.smoothEnergy + burst);
        const drive = SpeedFlowFX.fillDrive(this._drive || (this._drive = {}), state, driveEnergy);
        drive.micro = micro;
        if (state === "live") {
          drive.amp = Math.max(0.08, drive.amp * (1 + micro * 0.06));
          drive.turb = Math.max(0.01, drive.turb * (1 + micro * 0.12));
          drive.alpha = SpeedFlowFX.clamp01(drive.alpha * (1 + micro * 0.10));
          drive.particleAlpha = SpeedFlowFX.clamp01(drive.particleAlpha * (1 + micro * 0.14));
          drive.shimmer = Math.max(0.1, drive.shimmer + micro * 0.18);
          drive.trail = Math.max(0.05, drive.trail * (1 + micro * 0.10));
          drive.widthTurb = Math.max(0.02, drive.widthTurb * (1 + micro * 0.10));
          drive.glow = Math.max(0.02, drive.glow * (1 + micro * 0.08));
        }
        if (calm) {
          // Reduced-motion: still alive and speed-responsive, but calmer and
          // less turbulent, with almost no trailing particles.
          drive.amp *= 0.90;
          drive.turb *= 0.62;
          drive.alpha *= 0.94;
          drive.particleAlpha *= 0.6;
          drive.trail *= 0.25;
          drive.shimmer *= 0.72;
        }
        const rate = (0.028 + 0.42 * Math.pow(driveEnergy, 1.30))
          * (1 + micro * 0.16) * (calm ? 0.78 : 1);
        if (dt > 0) this.phase += dt * rate;
        SpeedFlowFX.draw(this, size.W, size.H, size.dpr, this.palette, state, drive, this.phase);
        this.dirty = false;
        // Always-on continuous loop in live, idle and paused states.
        return true;
      },
      clampRatio(v) {
        return Math.max(0, Math.min(1, Number(v) || 0));
      },
    };
    if (media && typeof media.addEventListener === "function") {
      media.addEventListener("change", (ev) => {
        meter.reduced = !!ev.matches;
        meter.dirty = true;
        SpeedFlowFX.kick();
      });
    }
    if (typeof ResizeObserver === "function") {
      try {
        meter._ro = new ResizeObserver((entries) => {
          const entry = entries[entries.length - 1];
          const r = entry && entry.contentRect;
          const vis = !!r && r.width >= 4 && r.height >= 4;
          const changed = vis !== meter.visible;
          meter.visible = vis;
          if (vis) {
            meter.dirty = true;
            SpeedFlowFX.kick();
          } else if (changed) {
            meter.dirty = true;
          }
        });
        meter._ro.observe(wrapper);
      } catch {}
    }
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("resize", () => { meter.dirty = true; SpeedFlowFX.kick(); }, { passive: true });
    }
    this.meters.push(meter);
    this.kick();
    return meter;
  },
};

const VisualFX = {
  countUp(el, to, { duration = 700, format = (v) => Math.round(v).toString() } = {}) {
    if (!el) return;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      el.textContent = format(to);
      return;
    }
    const from = 0;
    const start = performance.now();
    const tick = (now) => {
      const t = Utils.clamp((now - start) / duration, 0, 1);
      const eased = 1 - Math.pow(1 - t, 3);
      el.textContent = format(from + (to - from) * eased);
      if (t < 1) requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  },

  /**
   * Drive the abstract data-flow visualization from a real speed ratio plus
   * the raw bytes/sec measurement that produced it.
   *
   * The wrapper receives high-precision CSS variables immediately, and every
   * raw speed delta feeds a small no-dead-zone precision channel: signed
   * speed changes are compressed with tanh (so a ~1 KB/s change produces a
   * subtle but real change even at high speeds) while opposing measurement
   * noise cancels and decays instead of accumulating.  Coarse motion uses an
   * absolute logarithmic speed ratio; all animation is delta-time based and
   * frame-rate independent, targeting 120 Hz RAF while staying smooth at 60.
   * Every state stays animated; reduced-motion gets a calmer/slower variant.
   */
  speedMeter(root) {
    const el = root && root.jquery ? root[0] : root;
    let ratio = 0;
    let state = "idle";
    let rawBps = null;
    let lastBps = null;

    const clamp01 = (v) => Math.max(0, Math.min(1, Number(v) || 0));
    const energyFor = () => (state === "live" ? Math.pow(clamp01(ratio), 0.80) : 0);

    const snapshot = { state: "idle", ratio: 0, bps: null };
    let flow = null;
    if (el && typeof el.querySelector === "function") {
      const canvas = el.querySelector(".speed-flow-canvas");
      if (canvas && typeof canvas.getContext === "function") {
        try {
          flow = SpeedFlowFX.attach(el, canvas, () => snapshot);
        } catch { flow = null; }
      }
    }

    let lastKey = "";
    const apply = (refreshTheme) => {
      if (!el || !el.style) return;
      const r = clamp01(ratio);
      let response = 0;
      if (state === "live" && rawBps !== null) {
        if (lastBps !== null && rawBps !== lastBps) {
          // 4096 B/s scale gives ~0.245 response for a 1 KB/s change, smoothly
          // saturating for large bursts and preserving continuous tiny deltas.
          response = Math.tanh((rawBps - lastBps) / 4096);
          if (flow) flow.nudge(response);
        }
        lastBps = rawBps;
      } else {
        lastBps = null;
      }
      snapshot.state = state;
      snapshot.ratio = r;
      snapshot.bps = rawBps;
      el.style.setProperty("--speed-ratio", r.toFixed(8));
      el.style.setProperty("--flow-energy", energyFor().toFixed(6));
      el.style.setProperty("--speed-response", response.toFixed(4));
      if (el.dataset) el.dataset.state = state;
      const bpsKey = rawBps === null ? "" : rawBps.toFixed(3);
      const key = state + "|" + r.toFixed(8) + "|" + bpsKey;
      if (flow && (refreshTheme || key !== lastKey)) {
        if (refreshTheme) flow.refreshTheme();
        flow.invalidate();
      }
      lastKey = key;
    };

    return {
      set(nextRatio, nextState, nextBps) {
        ratio = Number.isFinite(Number(nextRatio)) ? clamp01(Number(nextRatio)) : 0;
        if (nextState) state = nextState;
        if (nextBps !== undefined && nextBps !== null && Number.isFinite(Number(nextBps))) {
          rawBps = Math.max(0, Number(nextBps));
        }
        apply(false);
      },
      redraw() {
        apply(true);
      },
    };
  },

  initRipple() {
    document.addEventListener("pointerdown", (e) => {
      if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
      const host = e.target.closest(".btn, .chip, .nav-item, .icon-btn, .tab-btn, .seg-btn, .ctx-item");
      if (!host || host.disabled) return;
      const rect = host.getBoundingClientRect();
      const ripple = document.createElement("span");
      const size = Math.max(rect.width, rect.height) * 2.1;
      ripple.className = "ripple";
      ripple.style.width = ripple.style.height = size + "px";
      ripple.style.left = (e.clientX - rect.left - size / 2) + "px";
      ripple.style.top = (e.clientY - rect.top - size / 2) + "px";
      host.appendChild(ripple);
      setTimeout(() => ripple.remove(), 650);
    }, { passive: true });
  },
};
