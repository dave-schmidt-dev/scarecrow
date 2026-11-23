// Scarecrow threshing motif, revision 2026-11-12-v1.
// The figure is the app's brand mark (field hat with wheat sprig, straw collar,
// stake) given straw-sleeve arms and a flail. render(svg, tMs) draws one exact
// frame, so review controls and frame captures share the same seam.
(() => {
  "use strict";
  const NS = "http://www.w3.org/2000/svg";
  const DURATION = 1800;
  const P = {
    surface: "#1f1f21", ground: "#2a2b2e", tan: "#d2b48c", tanShade: "#b39466",
    tanDeep: "#8c7150", ink: "#17191c", gold: "#daa520", goldLight: "#e8c84a",
    wood: "#9a7447", woodDark: "#6e5232", chaff: "#a59a86",
  };

  // Brand mark paths (native/ScarecrowMac/Assets.xcassets/BrandMark.imageset), 1024 units.
  const MARK = {
    hat: "M301 409 334 232c7-39 27-70 52-70 31 0 73 42 118 63 45 22 96 40 148 44 45 3 75-11 103-3 23 7 28 30 32 67l11 113c4 37-7 65-37 74-96 28-331 14-419-17-36-13-49-45-41-94Zm89-178 67 35-46 5 28 31-56-35Zm307 125 51-25-29 38 42 2-65 21ZM347 331l35 48-22-13-18-35Zm291 79 55 18-38 5ZM306 439c140 54 331 70 485 29l3 25c-158 42-353 26-493-29ZM301 476c144 55 339 70 496 27l4 21c-161 44-360 29-505-28Z",
    band: ["M306 439c140 54 331 70 485 29l3 25c-158 42-353 26-493-29Z", "M301 476c144 55 339 70 496 27l4 21c-161 44-360 29-505-28Z"],
    sprigStem: "M753 486c39-61 67-123 89-190l11 4c-21 72-49 137-88 196Z",
    sprigGrain: "m824 340 9-48 32-37-1 45-26 41Zm24-51 13-39 34-26-9 38-29 31Zm-45 91 7-43 28-35-1 42-26 37Zm-22 39 4-40 24-35 1 39-21 36Zm56-79 37-27 39-4-29 25-43 15Zm-22 37 39-21 39 2-34 21-42 8Zm-21 39 37-15 35 7-34 16-40 1Zm-20 38 33-10 31 10-31 11-35-3Z",
    collar: "M129 527c42-21 103-43 186-67 32-9 69-9 101 0 82 23 183 31 289 22 34-3 65 1 94 13l98 41c14 6 13 21-2 26l-72 22 37 18c11 6 8 18-4 21l-116 24 24 20c8 7 3 17-8 18l-132 9 15 24c5 9-3 17-13 15l-103-22-8 29c-3 10-15 12-22 4l-31-37-71 30c-8 3-17-2-16-11l4-35-117 10c-12 1-16-14-6-20l38-24-133-7c-13-1-16-17-5-23l47-25-82-19c-15-4-17-22-3-29Z",
    fringe: "M348 717 386 678l24 56 24-52 25 63 24-60 27 63 28-63 24 59 27-64 24 53 27-57 37 41-36 41-15-18-10 51-35-28-12 56-32-36-22 54-28-48-34 44-20-55-38 32-8-55-22 13-17-51Z",
  };
  // The mark sits at scene scale 0.6; the stake foot is the lean pivot.
  const MARK_T = { x: 10, y: 300, s: 0.6 };
  const toScene = (x, y) => [MARK_T.x + x * MARK_T.s, MARK_T.y + y * MARK_T.s];
  const FOOT = toScene(515, 957);
  const GROUND_Y = FOOT[1];

  const clamp = (v, a = 0, b = 1) => Math.max(a, Math.min(b, v));
  const smooth = (v) => { v = clamp(v); return v * v * (3 - 2 * v); };
  const easeIn = (v) => { v = clamp(v); return v * v * v; };
  const easeOut = (v) => { v = clamp(v); return 1 - Math.pow(1 - v, 3); };
  const mix = (a, b, t) => a + (b - a) * t;
  const rad = (d) => (d * Math.PI) / 180;

  // Grip keys: hand position and handle angle (degrees, 0 = right, + = down).
  // Lift with anticipation, a fast accelerating strike, a short recoil, then settle.
  const KEYS = [
    { t: 0.00, x: 545, y: 640, a: -30, ease: smooth },
    { t: 0.40, x: 548, y: 548, a: -84, ease: easeIn },
    { t: 0.56, x: 528, y: 706, a: -12, ease: easeOut },
    { t: 0.64, x: 534, y: 694, a: -18, ease: smooth },
    { t: 1.00, x: 545, y: 640, a: -30, ease: smooth },
  ];
  const IMPACT = 0.56;
  const HANDLE = 250, SWINGLE = 170;
  function grip(u) {
    u = ((u % 1) + 1) % 1;
    for (let i = 0; i < KEYS.length - 1; i++) {
      const k0 = KEYS[i], k1 = KEYS[i + 1];
      if (u <= k1.t) {
        const e = k1.ease((u - k0.t) / (k1.t - k0.t));
        return { x: mix(k0.x, k1.x, e), y: mix(k0.y, k1.y, e), a: mix(k0.a, k1.a, e) };
      }
    }
    return { ...KEYS[0] };
  }
  const tipOf = (g) => [g.x + HANDLE * Math.cos(rad(g.a)), g.y + HANDLE * Math.sin(rad(g.a))];

  // Sheaf: stalk bases and heads; the swingle cannot pass below the head line.
  const SHEAF = { x0: 640, x1: 900, headY: 772, tieY: 852 };

  // The swingle is a damped pendulum hung from the moving handle tip. Simulate
  // three loops at 1 ms and keep the last, so the table is a steady loop.
  const SWING = (() => {
    const steps = DURATION, table = new Float64Array(steps);
    const g = 5200, damping = 2.4, dt = 0.001;
    const pos = (ms) => tipOf(grip(ms / DURATION));
    let phi = rad(95), w = 0;
    for (let loop = 0; loop < 3; loop++) {
      for (let i = 0; i < steps; i++) {
        const ms = i;
        const p0 = pos(ms - 1), p1 = pos(ms), p2 = pos(ms + 1);
        const ax = (p2[0] - 2 * p1[0] + p0[0]) / (dt * dt);
        const ay = (p2[1] - 2 * p1[1] + p0[1]) / (dt * dt);
        const tx = -Math.sin(phi), ty = Math.cos(phi);
        const acc = (g * Math.cos(phi) - (ax * tx + ay * ty)) / SWINGLE - damping * w;
        w += acc * dt;
        phi += w * dt;
        // Contact: the swingle lands on the heads and stops dead.
        const end = [p1[0] + SWINGLE * Math.cos(phi), p1[1] + SWINGLE * Math.sin(phi)];
        if (end[1] > SHEAF.headY && end[0] > SHEAF.x0 - 40) {
          const s = clamp((SHEAF.headY - p1[1]) / SWINGLE, -1, 1);
          phi = Math.asin(s);
          if (Math.cos(phi) < 0) phi = Math.PI - phi;
          w = 0;
        }
        if (loop === 2) table[i] = phi;
      }
    }
    return table;
  })();
  const swingAt = (ms) => SWING[Math.floor(((ms % DURATION) + DURATION) % DURATION)];

  // Two-bone arm: returns the elbow for a shoulder and hand, bending downward.
  function elbow(s, h, l1, l2, bend) {
    const dx = h[0] - s[0], dy = h[1] - s[1];
    const d = clamp(Math.hypot(dx, dy), 1, l1 + l2 - 0.01);
    const a = Math.acos(clamp((l1 * l1 + d * d - l2 * l2) / (2 * l1 * d), -1, 1));
    const base = Math.atan2(dy, dx) + bend * a;
    return [s[0] + l1 * Math.cos(base), s[1] + l1 * Math.sin(base)];
  }

  // Seeded kernels and chaff released at impact.
  const KERNELS = [[-180, -620], [-60, -760], [70, -700], [190, -560], [-120, -480], [130, -820], [10, -540]];
  const CHAFF = [[-30, -260, 40], [60, -300, -55], [140, -220, 70], [-90, -200, -30]];
  const sinceImpact = (ms) => {
    const t = (((ms % DURATION) + DURATION) % DURATION) / DURATION;
    return t >= IMPACT ? (t - IMPACT) * DURATION / 1000 : (t + 1 - IMPACT) * DURATION / 1000;
  };

  const node = (tag, attrs, parent) => {
    const el = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
    if (parent) parent.appendChild(el);
    return el;
  };
  const f = (n) => n.toFixed(1);

  function drawArm(parent, shoulder, hand, color, width) {
    const e = elbow(shoulder, hand, 92, 92, 1);
    const d = `M${f(shoulder[0])} ${f(shoulder[1])} L${f(e[0])} ${f(e[1])} L${f(hand[0])} ${f(hand[1])}`;
    // Ink outline so the sleeve separates from the collar.
    node("path", { d, fill: "none", stroke: P.ink, "stroke-width": width + 8, "stroke-linecap": "round", "stroke-linejoin": "round" }, parent);
    node("path", { d: `M${f(shoulder[0])} ${f(shoulder[1])} L${f(e[0])} ${f(e[1])} L${f(hand[0])} ${f(hand[1])}`,
      fill: "none", stroke: color, "stroke-width": width, "stroke-linecap": "round", "stroke-linejoin": "round" }, parent);
    // Straw tuft at the cuff.
    const ang = Math.atan2(hand[1] - e[1], hand[0] - e[0]);
    [-0.5, 0, 0.5].forEach((o) => {
      const a = ang + Math.PI + o;
      node("line", { x1: f(hand[0] - 10 * Math.cos(ang)), y1: f(hand[1] - 10 * Math.sin(ang)),
        x2: f(hand[0] + 26 * Math.cos(a) - 10 * Math.cos(ang)), y2: f(hand[1] + 26 * Math.sin(a) - 10 * Math.sin(ang)),
        stroke: P.gold, "stroke-width": 6, "stroke-linecap": "round" }, parent);
    });
  }

  // One wheat ear: alternating grains up a short rachis, like the hat sprig.
  function ear(parent, x, y, angle, scale, tone) {
    const g = node("g", { transform: `translate(${f(x)} ${f(y)}) rotate(${f(angle)}) scale(${scale.toFixed(2)})` }, parent);
    node("line", { x1: 0, y1: 0, x2: 0, y2: -78, stroke: tone, "stroke-width": 5, "stroke-linecap": "round" }, g);
    for (let k = 0; k < 5; k++) {
      const yy = -10 - k * 15, w = 11 - k * 1.2;
      node("ellipse", { cx: -w * 0.9, cy: yy, rx: w, ry: 15, transform: `rotate(-24 ${-w * 0.9} ${yy})`, fill: tone }, g);
      node("ellipse", { cx: w * 0.9, cy: yy - 6, rx: w, ry: 15, transform: `rotate(24 ${w * 0.9} ${yy - 6})`, fill: tone }, g);
    }
    node("line", { x1: 0, y1: -82, x2: 0, y2: -104, stroke: tone, "stroke-width": 3, "stroke-linecap": "round" }, g);
  }

  function drawSheaf(parent, squash) {
    const pivotY = SHEAF.tieY + 48;
    const g = node("g", { transform: `translate(0 ${f(pivotY)}) scale(1 ${squash.toFixed(3)}) translate(0 ${f(-pivotY)})` }, parent);
    const n = 7, cx = (SHEAF.x0 + SHEAF.x1) / 2;
    const order = [0, 6, 1, 5, 2, 4, 3];
    order.forEach((i) => {
      const u = i / (n - 1), spread = u - 0.5;
      const baseX = cx + spread * 120, topX = cx + spread * 230;
      const topY = SHEAF.headY + 26 + Math.abs(spread) * 40 - (i === 3 ? 10 : 0);
      node("path", { d: `M${f(baseX)} ${f(GROUND_Y)} Q${f(cx + spread * 40)} ${f(SHEAF.tieY)} ${f(topX)} ${f(topY)}`,
        fill: "none", stroke: i % 2 ? P.tanShade : P.tan, "stroke-width": 10, "stroke-linecap": "round" }, g);
      ear(g, topX, topY, spread * 50, 0.95 - Math.abs(spread) * 0.25, i % 2 ? P.gold : P.goldLight);
    });
    node("rect", { x: f(cx - 64), y: SHEAF.tieY - 6, width: 128, height: 24, rx: 9, fill: P.tanDeep }, g);
  }

  function render(svg, ms) {
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    const t = (((ms % DURATION) + DURATION) % DURATION) / DURATION;
    const g = grip(t);
    const tip = tipOf(g);
    const phi = swingAt(ms);
    const end = [tip[0] + SWINGLE * Math.cos(phi), tip[1] + SWINGLE * Math.sin(phi)];
    const dtI = sinceImpact(ms);

    // Body lean: back on the lift, into the strike, settling after.
    const lean = t < 0.4 ? mix(0, -3, smooth(t / 0.4)) : t < IMPACT ? mix(-3, 4, easeIn((t - 0.4) / (IMPACT - 0.4))) : mix(4, 0, smooth((t - IMPACT) / (1 - IMPACT)));
    // Hat lags the body: a damped bounce after impact.
    const hatDrop = 14 * Math.exp(-7 * dtI) * Math.sin(dtI * 26);
    const squash = 1 - 0.11 * Math.exp(-9 * dtI) * Math.cos(dtI * 30);

    node("ellipse", { cx: f(FOOT[0]), cy: f(GROUND_Y + 8), rx: 120, ry: 16, fill: P.ground }, svg);
    node("ellipse", { cx: f((SHEAF.x0 + SHEAF.x1) / 2), cy: f(GROUND_Y + 8), rx: 150, ry: 18, fill: P.ground }, svg);
    drawSheaf(svg, squash);

    const body = node("g", { transform: `rotate(${lean.toFixed(2)} ${f(FOOT[0])} ${f(FOOT[1])})` }, svg);
    const hand2 = [g.x + 64 * Math.cos(rad(g.a)), g.y + 64 * Math.sin(rad(g.a))];
    // Far arm behind the body.
    drawArm(body, toScene(560, 600), hand2, P.tanShade, 30);
    const mark = node("g", { transform: `translate(${MARK_T.x} ${MARK_T.y}) scale(${MARK_T.s})` }, body);
    node("path", { d: "M486 806h58v151h-58z", fill: P.tanDeep }, mark);
    node("path", { d: MARK.fringe, fill: P.tan }, mark);
    node("path", { d: MARK.collar, fill: P.tan }, mark);
    const hat = node("g", { transform: `translate(0 ${(hatDrop / MARK_T.s).toFixed(2)})` }, mark);
    node("path", { d: MARK.hat, fill: P.tan, "fill-rule": "evenodd" }, hat);
    MARK.band.forEach((d) => node("path", { d, fill: P.ink }, hat));
    node("path", { d: MARK.sprigStem, fill: P.gold }, hat);
    node("path", { d: MARK.sprigGrain, fill: P.gold }, hat);

    // Flail: handle, hinge, swingle.
    node("line", { x1: f(g.x - 30 * Math.cos(rad(g.a))), y1: f(g.y - 30 * Math.sin(rad(g.a))), x2: f(tip[0]), y2: f(tip[1]),
      stroke: P.wood, "stroke-width": 18, "stroke-linecap": "round" }, body);
    node("line", { x1: f(tip[0]), y1: f(tip[1]), x2: f(end[0]), y2: f(end[1]),
      stroke: P.woodDark, "stroke-width": 24, "stroke-linecap": "round" }, body);
    node("circle", { cx: f(tip[0]), cy: f(tip[1]), r: 9, fill: P.tanDeep }, body);
    // Near arm in front of the handle.
    drawArm(body, toScene(700, 590), [g.x, g.y], P.tanShade, 34);

    // Kernels: ballistic from the struck heads, one soft bounce, then fade.
    const cx = (SHEAF.x0 + SHEAF.x1) / 2, cy = SHEAF.headY - 10;
    KERNELS.forEach(([vx, vy], i) => {
      const s = dtI;
      if (s > 0.75) return;
      let x = cx + vx * s, y = cy + vy * s + 0.5 * 2600 * s * s;
      if (y > GROUND_Y) y = GROUND_Y - (y - GROUND_Y) * 0.15;
      const o = s < 0.04 ? s / 0.04 : 1 - smooth((s - 0.5) / 0.25);
      node("ellipse", { cx: f(x), cy: f(y), rx: 10, ry: 15, fill: i % 2 ? P.gold : P.goldLight,
        transform: `rotate(${f(vx / 8 + s * 300)} ${f(x)} ${f(y)})`, opacity: o.toFixed(2) }, svg);
    });
    // Chaff: light flecks that float up and drift away.
    CHAFF.forEach(([vx, vy, spin], i) => {
      const s = dtI;
      if (s > 1.2) return;
      const x = cx + vx * s + 60 * s * s, y = cy - 20 + vy * s + 120 * s * s;
      const o = 0.85 * (s < 0.06 ? s / 0.06 : 1 - smooth((s - 0.4) / 0.8));
      node("line", { x1: f(x - 12), y1: f(y), x2: f(x + 12), y2: f(y), stroke: P.chaff, "stroke-width": 5,
        "stroke-linecap": "round", transform: `rotate(${f(spin * s * 4 + i * 30)} ${f(x)} ${f(y)})`, opacity: o.toFixed(2) }, svg);
    });
  }

  window.threshing = { render, DURATION, IMPACT };
})();
