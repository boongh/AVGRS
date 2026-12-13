"use strict";

const byId = (id) => document.getElementById(id);
const SVG_NS = "http://www.w3.org/2000/svg";
const prefersReducedMotion = Boolean(
  window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches
);

let latestData = null;
let refreshTimer = null;
let refreshing = false;
let disconnected = false;
let tracePaused = false;
let focusedExpId = null;
let focusedTier = null;

let initializedSnapshot = false;
const seenExps = new Map();
const seenBranches = new Map();
const seenLits = new Set();
const newExps = new Map();
const newLits = new Map();
const liveDeltas = [];
let totalDeltaCount = 0;

let torusSpin = 1.99;
let torusShockwave = 0;
let radarSweepAngle = -0.65;
let cachedBeziers = [];
let pipelineActiveFlow = false;
let pipelinePacketNodes = [];
let lastAnimTime = 0;

function text(id, value) {
  const node = byId(id);
  if (node && node.textContent !== value) node.textContent = value;
}

function el(tag, textVal, className) {
  const node = document.createElement(tag);
  if (textVal != null) node.textContent = textVal;
  if (className) node.className = className;
  return node;
}

function svgEl(tag, attrs) {
  const node = document.createElementNS(SVG_NS, tag);
  if (attrs) {
    for (const [key, val] of Object.entries(attrs)) {
      node.setAttribute(key, String(val));
    }
  }
  return node;
}

function duration(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor(s / 60) % 60}m`;
  return `${Math.floor(s / 86400)}d ${Math.floor(s / 3600) % 24}h`;
}

function shortText(val, maxLen) {
  if (!val) return "";
  return val.length > maxLen ? `${val.slice(0, maxLen - 1)}…` : val;
}

function toneForStatus(statusText) {
  const st = (statusText || "").toLowerCase();
  if (st.includes("fail") || st === "interrupted" || st === "error" || st === "unavailable") return "error";
  if (st.includes("abort") || st.includes("defer") || st === "stale" || st === "warn" || st === "inconsistent") return "warn";
  if (["active", "running", "completed", "impl_ready", "queued", "live", "researching", "implementing", "verifying", "synthesizing"].includes(st)) {
    return "live";
  }
  return "quiet";
}

function labelForStatus(value) {
  if (!value) return "—";
  return value.replaceAll("_", " ").toUpperCase();
}

function mulberry32(seed) {
  let a = seed >>> 0;
  return function nextRand() {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function setupCanvas(canvas) {
  if (!canvas || !canvas.parentElement) return null;
  const rect = canvas.parentElement.getBoundingClientRect();
  const w = Math.max(1, Math.floor(rect.width));
  const h = Math.max(1, Math.floor(rect.height));
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const targetW = Math.floor(w * dpr);
  const targetH = Math.floor(h * dpr);
  if (canvas.width !== targetW || canvas.height !== targetH) {
    canvas.width = targetW;
    canvas.height = targetH;
  }
  const ctx = canvas.getContext("2d");
  if (!ctx) return null;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx, w, h };
}

function detectDeltas(data) {
  const nowMs = Date.now();
  for (const [expId, ts] of newExps.entries()) {
    if (nowMs - ts > 90_000) newExps.delete(expId);
  }
  for (const [litId, ts] of newLits.entries()) {
    if (nowMs - ts > 90_000) newLits.delete(litId);
  }

  const nextExps = new Map();
  for (const exp of data.experiments || []) {
    const snap = {
      status: exp.status,
      tier: exp.tier_reached ?? 0,
      score: exp.primary_score,
      hasTel: Boolean(exp.telemetry && exp.telemetry.tiers && Object.keys(exp.telemetry.tiers).length),
      attempts: exp.worker_attempts ?? 0,
    };
    nextExps.set(exp.exp_id, snap);

    if (initializedSnapshot) {
      const prev = seenExps.get(exp.exp_id);
      if (!prev) {
        newExps.set(exp.exp_id, nowMs);
        totalDeltaCount += 1;
        torusShockwave = 1.0;
        liveDeltas.unshift({
          ts: data.observed_at,
          age_sec: 0,
          kind: "NEW",
          tone: toneForStatus(exp.status),
          ref: exp.exp_id,
          message: `Discovered ${exp.exp_id} (${exp.status}) · ${shortText(exp.title, 70)}`,
        });
      } else if (
        prev.status !== snap.status
        || prev.tier !== snap.tier
        || prev.hasTel !== snap.hasTel
        || prev.attempts !== snap.attempts
      ) {
        newExps.set(exp.exp_id, nowMs);
        totalDeltaCount += 1;
        torusShockwave = 1.0;
        const msg = snap.hasTel && !prev.hasTel
          ? `Telemetry landed · T${snap.tier} · score ${snap.score != null ? snap.score.toFixed(4) : "—"}`
          : `Transition ${prev.status} -> ${snap.status} (T${snap.tier}, gates ${snap.attempts})`;
        liveDeltas.unshift({
          ts: data.observed_at,
          age_sec: 0,
          kind: "DELTA",
          tone: toneForStatus(exp.status),
          ref: exp.exp_id,
          message: msg,
        });
      }
    }
  }

  const nextBranches = new Map();
  for (const run of data.workflows?.runs || []) {
    for (const branch of run.branches || []) {
      const bKey = `${run.run_id}:${branch.slot}`;
      const bVal = `${branch.stage}:${branch.exp_id || ""}`;
      nextBranches.set(bKey, bVal);
      if (initializedSnapshot && seenBranches.get(bKey) !== bVal) {
        totalDeltaCount += 1;
        torusShockwave = Math.max(torusShockwave, 0.72);
        liveDeltas.unshift({
          ts: data.observed_at,
          age_sec: 0,
          kind: "SWARM",
          tone: toneForStatus(branch.stage),
          ref: branch.exp_id || `${run.run_id.slice(0, 6)}#${branch.slot ?? "?"}`,
          message: `Slot ${branch.slot ?? "?"} (${branch.strategy || "CORE"}) -> ${labelForStatus(branch.stage)}`,
        });
      }
    }
  }

  seenExps.clear();
  for (const [k, v] of nextExps) seenExps.set(k, v);
  seenBranches.clear();
  for (const [k, v] of nextBranches) seenBranches.set(k, v);

  const nextLits = new Set();
  for (const lit of data.literature?.items || []) {
    nextLits.add(lit.lit_id);
    if (initializedSnapshot && !seenLits.has(lit.lit_id)) {
      newLits.set(lit.lit_id, nowMs);
      totalDeltaCount += 1;
      torusShockwave = Math.max(torusShockwave, 0.85);
      liveDeltas.unshift({
        ts: data.observed_at,
        age_sec: 0,
        kind: "LIT",
        tone: lit.category === "KNOWN_DEAD_END" ? "error" : (lit.category === "KNOWN_BASELINE" ? "live" : "quiet"),
        ref: lit.lit_id,
        message: `${lit.category} · ${shortText(lit.title, 70)}`,
      });
    }
  }
  seenLits.clear();
  for (const lid of nextLits) seenLits.add(lid);

  if (liveDeltas.length > 40) liveDeltas.length = 40;
  initializedSnapshot = true;
}

function pickFocusedExperiment(data) {
  const exps = data.experiments || [];
  if (!exps.length) {
    focusedExpId = null;
    focusedTier = null;
    return null;
  }
  let chosen = exps.find((item) => item.exp_id === focusedExpId);
  if (!chosen) {
    chosen = exps.find(
      (item) => item.telemetry && item.telemetry.tiers && Object.keys(item.telemetry.tiers).length > 0
    ) || exps[0];
    focusedExpId = chosen.exp_id;
    focusedTier = null;
  }
  const tierKeys = Object.keys(chosen.telemetry?.tiers || {});
  if (tierKeys.length) {
    if (!focusedTier || !tierKeys.includes(focusedTier)) {
      focusedTier = tierKeys[tierKeys.length - 1];
    }
  } else {
    focusedTier = null;
  }
  return chosen;
}

function renderTicker(data) {
  const daemonHealth = data.daemon?.health || "missing";
  const activeRuns = (data.workflows?.runs || []).filter((r) => r.state === "active");
  const pill = byId("ticker-live-pill");
  const isLive = daemonHealth === "live" || activeRuns.length > 0;
  pill.dataset.tone = disconnected ? "error" : isLive ? "live" : "warn";
  pill.replaceChildren(
    el("i"),
    document.createTextNode(disconnected ? "OFFLINE" : activeRuns.length ? "SWARM ACTIVE" : "DAEMON ARMED")
  );
  text(
    "ticker-hb",
    data.daemon?.age_sec != null
      ? `HB ${duration(data.daemon.age_sec)} AGO`
      : `DAEMON ${daemonHealth.toUpperCase()}`
  );

  const deltaPill = byId("ticker-delta-pill");
  deltaPill.hidden = totalDeltaCount === 0;
  if (totalDeltaCount > 0) deltaPill.textContent = `+${totalDeltaCount} NEW`;

  const items = [
    { k: "DAEMON", v: daemonHealth.toUpperCase(), tone: daemonHealth === "live" ? "live" : "warn" },
    { k: "EXPERIMENTS", v: String(data.database?.experiment_count ?? 0), tone: "quiet" },
    {
      k: "BEST SCORE",
      v: data.database?.best_score != null ? `${data.database.best_score.toFixed(4)} (${data.database.best_exp_id})` : "UNSCORED",
      tone: data.database?.best_score != null ? "live" : "quiet",
    },
    {
      k: "QUEUE",
      v: `${data.queue?.running_count ?? 0} RUN / ${data.queue?.waiting ?? 0} WAIT / ${data.queue?.done_count ?? 0} DONE`,
      tone: (data.queue?.running_count || data.queue?.waiting) ? "live" : "quiet",
    },
    {
      k: "WORKTREES",
      v: `${data.worktrees?.active_count ?? 0} ACTIVE`,
      tone: (data.worktrees?.active_count ?? 0) > 0 ? "warn" : "quiet",
    },
    {
      k: "GRAPH",
      v: `${(data.edges || []).length} EDGES · ${data.literature?.total ?? 0} LIT`,
      tone: (data.edges || []).length > 0 ? "live" : "quiet",
    },
    {
      k: "VRAM CAP",
      v: `${Math.round((data.config?.vram_cap_fraction ?? 0.25) * 100)}% (${data.database?.peak_vram_mb != null ? `${Math.round(data.database.peak_vram_mb)}MB MAX` : "READY"})`,
      tone: "quiet",
    },
  ];

  for (const run of (data.workflows?.runs || []).slice(0, 2)) {
    items.push({
      k: `RUN ${run.run_id.slice(0, 8)}`,
      v: `${run.state.toUpperCase()} · ${shortText(run.phase || run.mode || "swarm", 36)}`,
      tone: toneForStatus(run.state),
    });
  }
  for (const exp of (data.experiments || []).slice(0, 3)) {
    const scoreTxt = exp.primary_score != null && exp.benchmark_mode !== "synthetic"
      ? ` · ${exp.primary_score.toFixed(4)}`
      : "";
    items.push({
      k: exp.exp_id.toUpperCase(),
      v: `${exp.status} · T${exp.tier_reached ?? 0}${scoreTxt}`,
      tone: toneForStatus(exp.status),
    });
  }
  for (const lit of (data.literature?.items || []).slice(0, 2)) {
    items.push({
      k: lit.lit_id.toUpperCase(),
      v: `${lit.category} · ${shortText(lit.title, 38)}`,
      tone: lit.category === "KNOWN_DEAD_END" ? "error" : (lit.category === "KNOWN_BASELINE" ? "live" : "quiet"),
    });
  }

  const buildRunNodes = () => items.flatMap((entry, idx) => {
    const span = el("span", null, "ticker-item");
    span.dataset.tone = entry.tone;
    span.append(el("span", entry.k, "tk-k"), el("span", entry.v, "tk-v"));
    if (idx === items.length - 1) return [span];
    return [span, el("span", "//", "ticker-sep")];
  });

  byId("ticker-track").replaceChildren(...buildRunNodes(), el("span", "//", "ticker-sep"), ...buildRunNodes());
}

function renderLedger(data) {
  const db = data.database || {};
  const bestPill = byId("ledger-best-pill");
  const hero = byId("ledger-hero");

  if (db.best_score != null) {
    text("ledger-hero-label", "BEST VERIFIED PRIMARY SCORE");
    hero.textContent = db.best_score.toFixed(4);
    hero.dataset.tone = "live";
    bestPill.textContent = (db.best_exp_id || "BEST").toUpperCase();
    bestPill.dataset.tone = "live";
    const bestExp = (data.experiments || []).find((item) => item.exp_id === db.best_exp_id);
    text("ledger-sub", bestExp ? shortText(bestExp.title, 64) : `Mean score ${db.mean_score != null ? db.mean_score.toFixed(4) : "—"}`);
  } else if ((db.experiment_count ?? 0) > 0) {
    text("ledger-hero-label", "VERIFIED REAL SCORE");
    hero.textContent = `${db.experiment_count} TRACKED`;
    hero.dataset.tone = "warn";
    bestPill.textContent = "PRE-BENCH";
    bestPill.dataset.tone = "warn";
    text("ledger-sub", "No verified real-data tier completions yet (live artifacts indexed)");
  } else {
    text("ledger-hero-label", "BEST VERIFIED PRIMARY SCORE");
    hero.textContent = "—";
    hero.dataset.tone = "quiet";
    bestPill.textContent = "EMPTY";
    bestPill.dataset.tone = "quiet";
    text("ledger-sub", "No experiments recorded in SQLite yet");
  }

  text("kpi-exps", String(db.experiment_count ?? 0));
  text("kpi-runs", String((data.workflows?.runs || []).length));
  text("kpi-gates", String(db.total_gate_failures ?? 0));
  text("kpi-worktrees", String(data.worktrees?.active_count ?? 0));
  text("ledger-db-health", (db.health || "unknown").toUpperCase());

  const counts = db.status_counts || {};
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1]);
  const total = entries.reduce((sum, [, count]) => sum + count, 0);

  const stackBar = byId("status-stack-bar");
  const stackSvg = svgEl("svg", { viewBox: "0 0 100 8", preserveAspectRatio: "none", width: "100%", height: "8" });
  const legendNodes = [];
  if (total > 0) {
    let cursorX = 0;
    entries.forEach(([statusName, cnt], idx) => {
      const w = idx === entries.length - 1 ? Math.max(0, 100 - cursorX) : (cnt / total) * 100;
      const tone = toneForStatus(statusName);
      const fillMap = { live: "#00684d", warn: "#c47f09", error: "#a13230", quiet: "#6b7d78" };
      stackSvg.append(svgEl("rect", {
        x: cursorX.toFixed(2),
        y: 0,
        width: Math.max(1.5, w).toFixed(2),
        height: 8,
        fill: fillMap[tone] || "#6b7d78",
      }));
      cursorX += w;

      const chip = el("span", null, "legend-chip");
      chip.dataset.tone = tone;
      chip.append(el("i"), document.createTextNode(`${statusName} ${cnt}`));
      legendNodes.push(chip);
    });
  } else {
    stackSvg.append(svgEl("rect", { x: 0, y: 0, width: 100, height: 8, fill: "#edf1eb" }));
    legendNodes.push(el("span", "No statuses recorded", "legend-chip"));
  }
  stackBar.replaceChildren(stackSvg);
  byId("status-legend").replaceChildren(...legendNodes);

  const tiers = db.tier_counts || {};
  const tierNodes = ["0", "1", "2", "3"].map((tierKey) => {
    const cnt = tiers[tierKey] ?? 0;
    const step = el("div", null, `funnel-step${cnt > 0 && tierKey !== "0" ? " is-active" : ""}`);
    step.append(el("span", `T${tierKey}`), el("strong", String(cnt)));
    return step;
  });
  byId("tier-funnel").replaceChildren(...tierNodes);

  text("ledger-vram", db.peak_vram_mb != null ? `${Math.round(db.peak_vram_mb)} MB` : "0 MB");
  text("ledger-wall", db.total_wall_clock_sec != null ? `${db.total_wall_clock_sec.toFixed(1)}s` : "0.0s");
}

function renderPipeline(data) {
  const runs = data.workflows?.runs || [];
  const activeRun = runs.find((r) => r.state === "active") || runs[0] || null;
  const exps = data.experiments || [];
  const statusCounts = data.database?.status_counts || {};

  const modePill = byId("pipeline-mode-pill");
  if (activeRun) {
    const tone = toneForStatus(activeRun.state);
    modePill.dataset.tone = tone;
    modePill.textContent = `${(activeRun.mode || "SWARM").toUpperCase()} · ${activeRun.state.toUpperCase()}`;
    const branchText = (activeRun.branches || [])
      .map((b) => `#${b.slot ?? "?"}:${b.stage}${b.exp_id ? `(${b.exp_id})` : ""}`)
      .join("  ");
    text(
      "pipeline-run-strip",
      `RUN ${activeRun.run_id.slice(0, 8)} · ${(activeRun.harness || "swarm").toUpperCase()} · ${activeRun.phase || "Idle"} · ${branchText || `${activeRun.branch_count} branches`}`
    );
  } else {
    modePill.dataset.tone = "quiet";
    modePill.textContent = "IDLE";
    text("pipeline-run-strip", "No workflow run snapshots recorded in state/runs/");
  }

  const branchStages = activeRun ? (activeRun.branches || []).map((b) => (b.stage || "").toLowerCase()) : [];
  const isActiveRun = activeRun?.state === "active";

  const proposing = (isActiveRun ? branchStages.filter((s) => s.includes("research")).length : 0) + (statusCounts.PROPOSED || 0);
  const worktrees = (data.worktrees?.active_count ?? 0) + (statusCounts.IN_PROGRESS || 0);
  const verifyPending = (isActiveRun ? branchStages.filter((s) => s.includes("verif") || s.includes("impl_ready")).length : 0) + (statusCounts.IMPL_READY || 0);
  const benchInFlight = (data.queue?.waiting ?? 0) + (data.queue?.running_count ?? 0);
  const synthActive = (data.synthesis?.pending ?? 0) + (isActiveRun ? branchStages.filter((s) => s.includes("synth")).length : 0);

  const verifiedDone = statusCounts.COMPLETED || 0;
  const blockedCount = (statusCounts.FAILED || 0) + (statusCounts.IMPL_FAILED || 0) + (statusCounts.ABORTED || 0);

  const stages = [
    {
      name: "PROPOSE",
      sub: proposing ? `${proposing} ACTIVE` : `${exps.length} LOGGED`,
      active: proposing > 0,
      tone: proposing > 0 ? "live" : exps.length ? "quiet" : "idle",
      color: "#00684d",
      icon: "node",
    },
    {
      name: "WORKTREE",
      sub: worktrees ? `${worktrees} OPEN` : `${data.worktrees?.active_count ?? 0} LOCKED`,
      active: worktrees > 0,
      tone: worktrees > 0 ? "live" : "quiet",
      color: "#1d6f7a",
      icon: "branch",
    },
    {
      name: "VERIFY",
      sub: verifyPending ? `${verifyPending} REVIEW` : `${data.database?.total_gate_failures ?? 0} GATES`,
      active: verifyPending > 0,
      tone: verifyPending > 0 ? "warn" : "quiet",
      color: "#895500",
      icon: "shield",
    },
    {
      name: "GPU BENCH",
      sub: benchInFlight ? `${benchInFlight} IN FLIGHT` : (data.daemon?.health === "live" ? "DAEMON LIVE" : "STANDBY"),
      active: benchInFlight > 0 || data.daemon?.health === "live",
      tone: benchInFlight > 0 ? "live" : (data.daemon?.health === "live" ? "live" : "quiet"),
      color: "#00684d",
      icon: "chip",
    },
    {
      name: "SYNTHESIS",
      sub: synthActive ? `${synthActive} PENDING` : `${data.synthesis?.completed ?? 0} SAVED`,
      active: synthActive > 0,
      tone: synthActive > 0 ? "live" : "quiet",
      color: "#182c28",
      icon: "doc",
    },
  ];

  pipelineActiveFlow = Boolean(isActiveRun || proposing || worktrees || verifyPending || (data.queue?.running_count ?? 0) || synthActive);

  const svg = byId("pipeline-svg");
  const nodes = [];
  const stageXs = [86, 224, 362, 500, 638];
  const cy = 66;

  // Bus rail tracks connecting all 5 nodes + split convergence rails to outcome badges
  nodes.push(svgEl("line", { x1: 86, y1: cy, x2: 638, y2: cy, stroke: "#cad5cd", "stroke-width": 3 }));
  nodes.push(svgEl("line", { x1: 86, y1: cy, x2: 638, y2: cy, stroke: "#348a79", "stroke-width": 1.6, "stroke-dasharray": "5 5", opacity: pipelineActiveFlow ? "0.9" : "0.35" }));
  nodes.push(svgEl("path", { d: `M 638 ${cy} C 674 ${cy}, 670 38, 704 38`, fill: "none", stroke: verifiedDone ? "#00684d" : "#b8c6be", "stroke-width": 1.8 }));
  nodes.push(svgEl("path", { d: `M 638 ${cy} C 674 ${cy}, 670 118, 704 118`, fill: "none", stroke: blockedCount ? "#a13230" : "#c9b3b2", "stroke-width": 1.8 }));

  stages.forEach((st, idx) => {
    const x = stageXs[idx];
    const g = svgEl("g");
    const boxW = 98;
    const boxH = 68;
    const bx = x - boxW / 2;
    const by = cy - boxH / 2;

    if (st.active) {
      g.append(svgEl("rect", {
        x: bx - 3, y: by - 3, width: boxW + 6, height: boxH + 6, rx: 8,
        fill: "none", stroke: st.color, "stroke-width": 1.4, opacity: "0.45",
      }));
    }

    g.append(svgEl("rect", {
      x: bx, y: by, width: boxW, height: boxH, rx: 6,
      fill: st.active ? "#ffffff" : "#f7f8f5",
      stroke: st.active ? st.color : "#c3cfc7",
      "stroke-width": st.active ? 1.8 : 1.1,
    }));

    g.append(svgEl("rect", { x: bx, y: by, width: boxW, height: 4, rx: 2, fill: st.active ? st.color : "#a6b6ad" }));

    // Minimalist geometric icon
    if (st.icon === "node") {
      g.append(svgEl("circle", { cx: x, cy: cy - 12, r: 8, fill: "none", stroke: st.color, "stroke-width": 1.6 }));
      g.append(svgEl("circle", { cx: x, cy: cy - 12, r: 2.8, fill: st.color }));
    } else if (st.icon === "branch") {
      g.append(svgEl("path", { d: `M ${x - 7} ${cy - 4} V ${cy - 18} M ${x - 7} ${cy - 10} C ${x} ${cy - 10}, ${x + 6} ${cy - 14}, ${x + 6} ${cy - 19}`, fill: "none", stroke: st.color, "stroke-width": 1.6 }));
      g.append(svgEl("circle", { cx: x + 6, cy: cy - 19, r: 2.3, fill: st.color }));
    } else if (st.icon === "shield") {
      g.append(svgEl("path", { d: `M ${x} ${cy - 21} L ${x + 8} ${cy - 17} V ${cy - 10} C ${x + 8} ${cy - 5}, ${x} ${cy - 2}, ${x} ${cy - 2} C ${x} ${cy - 2}, ${x - 8} ${cy - 5}, ${x - 8} ${cy - 10} V ${cy - 17} Z`, fill: "none", stroke: st.color, "stroke-width": 1.5 }));
    } else if (st.icon === "chip") {
      g.append(svgEl("rect", { x: x - 7, y: cy - 19, width: 14, height: 14, rx: 2, fill: "none", stroke: st.color, "stroke-width": 1.5 }));
      g.append(svgEl("rect", { x: x - 3, y: cy - 15, width: 6, height: 6, fill: st.color }));
    } else {
      g.append(svgEl("rect", { x: x - 6, y: cy - 20, width: 12, height: 15, rx: 1.5, fill: "none", stroke: st.color, "stroke-width": 1.5 }));
      g.append(svgEl("line", { x1: x - 3, y1: cy - 14, x2: x + 3, y2: cy - 14, stroke: st.color, "stroke-width": 1.4 }));
      g.append(svgEl("line", { x1: x - 3, y1: cy - 10, x2: x + 3, y2: cy - 10, stroke: st.color, "stroke-width": 1.4 }));
    }

    const titleTxt = svgEl("text", {
      x, y: cy + 8, "text-anchor": "middle", fill: "#182a27",
      "font-family": "IBM Plex Mono, monospace", "font-size": 10, "font-weight": 700,
    });
    titleTxt.textContent = st.name;

    const subTxt = svgEl("text", {
      x, y: cy + 23, "text-anchor": "middle", fill: st.active ? st.color : "#52635f",
      "font-family": "IBM Plex Mono, monospace", "font-size": 8.5, "font-weight": 600,
    });
    subTxt.textContent = st.sub;

    g.append(titleTxt, subTxt);
    nodes.push(g);
  });

  // Outcome endpoint badges
  const passBadge = svgEl("g");
  passBadge.append(svgEl("rect", { x: 696, y: 18, width: 58, height: 38, rx: 5, fill: verifiedDone ? "#e6f4ee" : "#f7f8f5", stroke: verifiedDone ? "#00684d" : "#c3cfc7", "stroke-width": 1.3 }));
  const passLbl = svgEl("text", { x: 725, y: 32, "text-anchor": "middle", fill: "#00684d", "font-family": "IBM Plex Mono, monospace", "font-size": 8, "font-weight": 700 });
  passLbl.textContent = "PASS";
  const passCnt = svgEl("text", { x: 725, y: 47, "text-anchor": "middle", fill: "#182a27", "font-family": "IBM Plex Mono, monospace", "font-size": 12, "font-weight": 700 });
  passCnt.textContent = String(verifiedDone);
  passBadge.append(passLbl, passCnt);

  const failBadge = svgEl("g");
  failBadge.append(svgEl("rect", { x: 696, y: 98, width: 58, height: 38, rx: 5, fill: blockedCount ? "#fae9e9" : "#f7f8f5", stroke: blockedCount ? "#a13230" : "#d4c3c3", "stroke-width": 1.3 }));
  const failLbl = svgEl("text", { x: 725, y: 112, "text-anchor": "middle", fill: "#a13230", "font-family": "IBM Plex Mono, monospace", "font-size": 8, "font-weight": 700 });
  failLbl.textContent = "FAIL";
  const failCnt = svgEl("text", { x: 725, y: 127, "text-anchor": "middle", fill: "#182a27", "font-family": "IBM Plex Mono, monospace", "font-size": 12, "font-weight": 700 });
  failCnt.textContent = String(blockedCount);
  failBadge.append(failLbl, failCnt);
  nodes.push(passBadge, failBadge);

  // Live strip footer inside SVG
  const footLbl = svgEl("text", { x: 38, y: 140, fill: "#52635f", "font-family": "IBM Plex Mono, monospace", "font-size": 9, "font-weight": 600 });
  footLbl.textContent = `GUARDRAILS: VRAM ${Math.round((data.config?.vram_cap_fraction ?? 0.25) * 100)}% CAP · MIN ${data.config?.min_steps_per_sec ?? 1.0} STEP/S · MAX ${data.config?.max_worker_attempts ?? 5} ATTEMPTS`;
  nodes.push(footLbl);

  // Animated traveling packets along the 5-stage bus
  pipelinePacketNodes = [];
  for (let p = 0; p < 4; p += 1) {
    const dot = svgEl("circle", {
      cx: 86,
      cy,
      r: pipelineActiveFlow ? 3.5 : 2.3,
      fill: p % 2 === 0 ? "#00684d" : "#348a79",
      opacity: pipelineActiveFlow ? "0.95" : "0.35",
    });
    pipelinePacketNodes.push(dot);
    nodes.push(dot);
  }

  svg.replaceChildren(...nodes);
}

function drawPhasePortrait(data, timeMs) {
  const s = setupCanvas(byId("canvas-phase"));
  if (!s) return;
  const { ctx, w, h } = s;
  ctx.clearRect(0, 0, w, h);

  const exps = data.experiments || [];
  const scored = exps.filter((e) => e.status === "COMPLETED" && e.primary_score != null && e.benchmark_mode !== "synthetic");
  const pill = byId("phase-mode-pill");
  const useScoreSpace = scored.length > 0;
  pill.dataset.tone = useScoreSpace ? "live" : "warn";
  pill.textContent = useScoreSpace ? "SCORE × LATENCY" : "ARTIFACT SPACE";

  const cx = w * 0.5;
  const cy = h * 0.52;
  const rad = Math.min(w * 0.42, h * 0.42);

  // Clean crisp radar rings
  ctx.strokeStyle = "rgba(24, 42, 39, 0.12)";
  ctx.lineWidth = 1;
  for (let r = 1; r <= 3; r += 1) {
    ctx.beginPath();
    ctx.arc(cx, cy, (rad * r) / 3, 0, Math.PI * 2);
    ctx.stroke();
  }
  ctx.beginPath();
  ctx.moveTo(cx - rad, cy);
  ctx.lineTo(cx + rad, cy);
  ctx.moveTo(cx, cy - rad);
  ctx.lineTo(cx, cy + rad);
  ctx.stroke();

  // Radar sweep sector
  const sweep = prefersReducedMotion ? -0.6 : radarSweepAngle;
  const grad = ctx.createRadialGradient(cx, cy, 4, cx, cy, rad);
  grad.addColorStop(0, "rgba(0, 104, 77, 0.20)");
  grad.addColorStop(1, "rgba(0, 104, 77, 0.03)");
  ctx.fillStyle = grad;
  ctx.beginPath();
  ctx.moveTo(cx, cy);
  ctx.arc(cx, cy, rad, sweep - 0.55, sweep);
  ctx.closePath();
  ctx.fill();

  ctx.strokeStyle = "rgba(0, 104, 77, 0.55)";
  ctx.lineWidth = 1.4;
  ctx.beginPath();
  ctx.moveTo(cx, cy);
  ctx.lineTo(cx + Math.cos(sweep) * rad, cy + Math.sin(sweep) * rad);
  ctx.stroke();

  // Axis captions
  ctx.fillStyle = "#52635f";
  ctx.font = '600 8.5px "IBM Plex Mono", monospace';
  ctx.textAlign = "left";
  ctx.fillText(useScoreSpace ? "SCORE ↑" : "HYP/WRITEUP ↑", 6, 11);
  ctx.textAlign = "right";
  ctx.fillText(useScoreSpace ? "WALL CLOCK →" : "DIFF / STAGE →", w - 6, h - 5);

  // Plot real experiments with non-overlapping label placement
  const toneColors = { live: "#00684d", warn: "#c47f09", error: "#a13230", quiet: "#52635f" };
  const maxWall = Math.max(10, ...exps.map((e) => e.wall_clock_sec || 0));
  const maxHyp = Math.max(2048, ...exps.map((e) => e.artifacts?.hypothesis_bytes || 0));
  const maxWriteup = Math.max(1024, ...exps.map((e) => (e.artifacts?.writeup_bytes || 0) + (e.artifacts?.diff_bytes || 0)));

  const plotted = [];
  let unscoredIdx = 0;
  exps.slice(0, 14).forEach((exp, idx) => {
    let nx;
    let ny;
    if (useScoreSpace && exp.primary_score != null && exp.benchmark_mode !== "synthetic") {
      nx = ((exp.wall_clock_sec || 1) / maxWall) * 1.4 - 0.7;
      const tier = exp.tier_reached != null && exp.tier_reached > 0 ? exp.tier_reached : 1;
      const composite = exp.composite_score != null ? exp.composite_score : (tier - 1) + exp.primary_score;
      ny = ((composite / 3.0) * 1.5) - 0.75;
    } else if (useScoreSpace) {
      const angle = Math.PI * 0.75 + unscoredIdx * 0.68;
      nx = Math.cos(angle) * 0.86;
      ny = Math.sin(angle) * 0.86;
      unscoredIdx += 1;
    } else {
      const hypFrac = (exp.artifacts?.hypothesis_bytes || 0) / maxHyp;
      const wupFrac = ((exp.artifacts?.writeup_bytes || 0) + (exp.artifacts?.diff_bytes || 0)) / maxWriteup;
      const angle = (idx * 2.05 + 0.55) % (Math.PI * 2);
      const dist = 0.28 + 0.56 * (0.5 * hypFrac + 0.5 * wupFrac);
      nx = Math.cos(angle) * dist;
      ny = Math.sin(angle) * dist;
    }
    const px = cx + nx * rad * 0.86;
    const py = cy - ny * rad * 0.86;
    const tone = toneForStatus(exp.status);
    const isSel = exp.exp_id === focusedExpId;

    if (isSel) {
      ctx.strokeStyle = "rgba(0, 104, 77, 0.45)";
      ctx.lineWidth = 1.3;
      ctx.beginPath();
      ctx.arc(px, py, 7.5 + Math.sin(timeMs * 0.005) * 1.4, 0, Math.PI * 2);
      ctx.stroke();
    }
    ctx.fillStyle = toneColors[tone] || "#52635f";
    ctx.beginPath();
    ctx.arc(px, py, isSel ? 4 : 3, 0, Math.PI * 2);
    ctx.fill();
    plotted.push({ id: exp.exp_id, px, py });
  });

  // Draw crisp labels with slight nudge if near previous point
  ctx.font = '700 8.5px "IBM Plex Mono", monospace';
  const placedLabels = [];
  plotted.forEach((pt) => {
    let lx = pt.px + 6;
    let ly = pt.py + 3;
    if (lx > w - 52) lx = pt.px - 44;
    for (const prev of placedLabels) {
      if (Math.abs(lx - prev.x) < 42 && Math.abs(ly - prev.y) < 11) {
        ly += ly <= prev.y ? -11 : 11;
      }
    }
    ly = Math.max(18, Math.min(h - 10, ly));
    placedLabels.push({ x: lx, y: ly });
    ctx.fillStyle = "rgba(255, 255, 255, 0.86)";
    ctx.fillRect(lx - 1.5, ly - 8, 46, 10);
    ctx.fillStyle = "#182a27";
    ctx.textAlign = "left";
    ctx.fillText(pt.id, lx, ly);
  });

  // Outer-ring blips for active swarm branches without an exp_id yet
  let activeCount = 0;
  for (const run of data.workflows?.runs || []) {
    if (run.state !== "active") continue;
    for (const branch of run.branches || []) {
      if (branch.exp_id) continue;
      const a = -0.8 + activeCount * 0.9;
      const bx = cx + Math.cos(a) * rad * 0.92;
      const by = cy + Math.sin(a) * rad * 0.92;
      ctx.fillStyle = "#00684d";
      ctx.beginPath();
      ctx.arc(bx, by, 3.2, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillText(`S${branch.slot ?? "?"}:${shortText(branch.stage, 10)}`, Math.min(w - 64, bx + 5), by - 4);
      activeCount += 1;
    }
  }

  // Update 6-row micro readout
  const dEl = byId("radar-daemon");
  const dHealth = (data.daemon?.health || "missing").toUpperCase();
  dEl.textContent = data.daemon?.age_sec != null ? `${dHealth} (${duration(data.daemon.age_sec)})` : dHealth;
  dEl.dataset.tone = data.daemon?.health === "live" ? "live" : "warn";

  text("radar-queue", `${data.queue?.running_count ?? 0} RUN / ${data.queue?.waiting ?? 0} WAIT`);
  text("radar-done", String(data.queue?.done_count ?? 0));
  text("radar-vram", data.database?.peak_vram_mb != null ? `${Math.round(data.database.peak_vram_mb)} MB` : "—");
  text(
    "radar-wall",
    `${data.database?.mean_score != null ? data.database.mean_score.toFixed(3) : "—"} / ${data.database?.total_wall_clock_sec != null ? `${data.database.total_wall_clock_sec.toFixed(1)}s` : "0s"}`
  );
  text("radar-graph", `${(data.edges || []).length}E · ${data.literature?.total ?? 0}L`);
}

/* ---------------- 2,800-STRAND 3D PARAMETER TORUS ---------------- */
const OUTER_STRANDS = 1000;
const MID_STRANDS = 900;
const THROAT_STRANDS = 900;
const SPIKE_COUNT = 136;
const rngTorus = mulberry32(0x41564752);

const outU = new Float32Array(OUTER_STRANDS);
const outV = new Float32Array(OUTER_STRANDS);
const outDU = new Float32Array(OUTER_STRANDS);
const outDV = new Float32Array(OUTER_STRANDS);
for (let i = 0; i < OUTER_STRANDS; i += 1) {
  outU[i] = rngTorus() * Math.PI * 2;
  outV[i] = rngTorus() * Math.PI * 2;
  outDU[i] = (rngTorus() > 0.5 ? 1 : -1) * (0.28 + rngTorus() * 0.58);
  outDV[i] = (rngTorus() > 0.5 ? 1 : -1) * (0.45 + rngTorus() * 0.95);
}

const midU = new Float32Array(MID_STRANDS);
const midV = new Float32Array(MID_STRANDS);
const midDU = new Float32Array(MID_STRANDS);
const midDV = new Float32Array(MID_STRANDS);
for (let m = 0; m < MID_STRANDS; m += 1) {
  midU[m] = rngTorus() * Math.PI * 2;
  midV[m] = rngTorus() * Math.PI * 2;
  midDU[m] = 0.34 + rngTorus() * 0.62;
  midDV[m] = (rngTorus() > 0.5 ? 1 : -1) * (0.55 + rngTorus() * 1.15);
}

const thrU = new Float32Array(THROAT_STRANDS);
const thrV = new Float32Array(THROAT_STRANDS);
const thrDU = new Float32Array(THROAT_STRANDS);
const thrDV = new Float32Array(THROAT_STRANDS);
for (let q = 0; q < THROAT_STRANDS; q += 1) {
  thrU[q] = rngTorus() * Math.PI * 2;
  const spread = (rngTorus() + rngTorus() - 1.0) * 1.32;
  thrV[q] = Math.PI + spread;
  thrDU[q] = (rngTorus() > 0.5 ? 1 : -1) * (0.22 + rngTorus() * 0.52);
  thrDV[q] = (rngTorus() > 0.5 ? 1 : -1) * (0.38 + rngTorus() * 0.82);
}

const spikeU = new Float32Array(SPIKE_COUNT);
const spikeV = new Float32Array(SPIKE_COUNT);
const spikeLen = new Float32Array(SPIKE_COUNT);
const spikeCol = [];
const SPIKE_COLORS = ["#f0fff7", "#94e7b7", "#34d399", "#22d3ee", "#d2ddd6", "#ffcf84"];
for (let j = 0; j < SPIKE_COUNT; j += 1) {
  spikeU[j] = (j / SPIKE_COUNT) * Math.PI * 2 + (rngTorus() - 0.5) * 0.06;
  spikeV[j] = (rngTorus() - 0.5) * 2.15;
  spikeLen[j] = 1.12 + rngTorus() * 0.25;
  spikeCol.push(SPIKE_COLORS[j % SPIKE_COLORS.length]);
}

function getTorusParams(w, h) {
  const cx = w * 0.435;
  const cy = h * 0.49;
  const dim = Math.min(w * 0.90, h * 0.96);
  return {
    cx,
    cy,
    dim,
    R: dim * 0.305,
    r: dim * 0.185,
    focal: dim * 1.95,
    cp: Math.cos(0.44),
    sp: Math.sin(0.44),
    cyw: Math.cos(-0.48),
    syw: Math.sin(-0.48),
  };
}

function projectTorus(p, u, v, radScale) {
  const rr = p.r * radScale;
  const x0 = (p.R + rr * Math.cos(v)) * Math.cos(u);
  const y0 = (p.R + rr * Math.cos(v)) * Math.sin(u);
  const z0 = rr * Math.sin(v);
  const y1 = y0 * p.cp - z0 * p.sp;
  const z1 = y0 * p.sp + z0 * p.cp;
  const x2 = x0 * p.cyw + z1 * p.syw;
  const z2 = -x0 * p.syw + z1 * p.cyw;
  const scale = p.focal / (p.focal + z2 + p.R * 0.28);
  return [p.cx + x2 * scale, p.cy + y1 * scale, z2];
}

function computeTorusRightAnchors(w, h) {
  const p = getTorusParams(w, h);
  const samples = [];
  let minY = 1e9;
  let maxY = -1e9;
  const uSteps = 120;
  const vSteps = 20;
  for (let iu = 0; iu < uSteps; iu += 1) {
    const u = (iu / uSteps) * Math.PI * 2;
    for (let iv = 0; iv < vSteps; iv += 1) {
      const v = -Math.PI + (iv / vSteps) * Math.PI * 2;
      const pt = projectTorus(p, u, v, 1.01);
      if (pt[1] < minY) minY = pt[1];
      if (pt[1] > maxY) maxY = pt[1];
      if (pt[0] > p.cx) samples.push(pt);
    }
  }
  const midY = (minY + maxY) * 0.5;
  const halfY = (maxY - minY) * 0.5;
  const fracTargets = [-0.30, -0.04, 0.24, 0.50];
  const anchors = fracTargets.map((frac) => {
    const ty = midY + halfY * frac;
    let best = [p.cx + p.R, ty];
    let bestX = -1e9;
    for (const sp of samples) {
      if (Math.abs(sp[1] - ty) <= 12 && sp[0] > bestX) {
        bestX = sp[0];
        best = [sp[0], sp[1]];
      }
    }
    return best;
  });

  const callX = p.cx + p.R * 0.22;
  let callBest = [callX, minY + 12];
  let callBestY = 1e9;
  for (const cp of samples) {
    if (Math.abs(cp[0] - callX) <= 16 && cp[1] < callBestY) {
      callBestY = cp[1];
      callBest = [cp[0], cp[1]];
    }
  }
  return { anchors, calloutRim: callBest };
}

function renderTorus(data) {
  const canvas = byId("canvas-torus");
  const s = setupCanvas(canvas);
  if (!s) return;
  const { ctx, w, h } = s;
  ctx.clearRect(0, 0, w, h);

  const p = getTorusParams(w, h);
  ctx.save();
  ctx.globalCompositeOperation = "lighter";

  // 1. Forest/mint ambient shell bloom
  const ambGrad = ctx.createRadialGradient(p.cx, p.cy, p.dim * 0.04, p.cx, p.cy, p.dim * 0.48);
  ambGrad.addColorStop(0, "rgba(148, 231, 183, 0.14)");
  ambGrad.addColorStop(0.45, "rgba(34, 211, 238, 0.07)");
  ambGrad.addColorStop(1, "rgba(15, 30, 26, 0)");
  ctx.fillStyle = ambGrad;
  ctx.beginPath();
  ctx.arc(p.cx, p.cy, p.dim * 0.48, 0, Math.PI * 2);
  ctx.fill();

  // 2. Outer geodesic filament shell (1,000 arcs)
  const outerStyles = [
    "rgba(44, 150, 114, 0.16)",
    "rgba(52, 211, 153, 0.14)",
    "rgba(34, 211, 238, 0.11)",
  ];
  ctx.lineWidth = 0.8;
  for (let b = 0; b < 3; b += 1) {
    ctx.beginPath();
    ctx.strokeStyle = outerStyles[b];
    for (let i = b; i < OUTER_STRANDS; i += 3) {
      const u0 = outU[i] + torusSpin;
      const v0 = outV[i];
      const du = outDU[i];
      const dv = outDV[i];
      const p0 = projectTorus(p, u0, v0, 1.0);
      const p1 = projectTorus(p, u0 + du * 0.35, v0 + dv * 0.35, 1.0);
      const p2 = projectTorus(p, u0 + du * 0.70, v0 + dv * 0.70, 1.0);
      const p3 = projectTorus(p, u0 + du, v0 + dv, 1.0);
      ctx.moveTo(p0[0], p0[1]);
      ctx.lineTo(p1[0], p1[1]);
      ctx.lineTo(p2[0], p2[1]);
      ctx.lineTo(p3[0], p3[1]);
    }
    ctx.stroke();
  }

  // 3. Mid-shell dense mint-cyan tangent chords (900 filaments)
  const midStyles = [
    "rgba(148, 231, 183, 0.17)",
    "rgba(167, 243, 208, 0.16)",
    "rgba(103, 232, 249, 0.12)",
  ];
  ctx.lineWidth = 0.75;
  for (let mb = 0; mb < 3; mb += 1) {
    ctx.beginPath();
    ctx.strokeStyle = midStyles[mb];
    for (let m = mb; m < MID_STRANDS; m += 3) {
      const mu0 = midU[m] + torusSpin;
      const mv0 = midV[m];
      const mp0 = projectTorus(p, mu0, mv0, 1.0);
      const mp1 = projectTorus(p, mu0 + midDU[m] * 0.5, mv0 + midDV[m] * 0.5, 1.0);
      const mp2 = projectTorus(p, mu0 + midDU[m], mv0 + midDV[m], 1.0);
      ctx.moveTo(mp0[0], mp0[1]);
      ctx.lineTo(mp1[0], mp1[1]);
      ctx.lineTo(mp2[0], mp2[1]);
    }
    ctx.stroke();
  }

  // 4. Incandescent inner-throat caustic filaments (900 bright mint/white strands)
  const thrStyles = [
    "rgba(209, 250, 229, 0.24)",
    "rgba(255, 255, 255, 0.28)",
    "rgba(148, 231, 183, 0.22)",
  ];
  ctx.lineWidth = 0.85;
  for (let tb = 0; tb < 3; tb += 1) {
    ctx.beginPath();
    ctx.strokeStyle = thrStyles[tb];
    for (let q = tb; q < THROAT_STRANDS; q += 3) {
      const tu0 = thrU[q] + torusSpin;
      const tv0 = thrV[q];
      const tp0 = projectTorus(p, tu0, tv0, 1.0);
      const tp1 = projectTorus(p, tu0 + thrDU[q] * 0.5, tv0 + thrDV[q] * 0.5, 1.0);
      const tp2 = projectTorus(p, tu0 + thrDU[q], tv0 + thrDV[q], 1.0);
      ctx.moveTo(tp0[0], tp0[1]);
      ctx.lineTo(tp1[0], tp1[1]);
      ctx.lineTo(tp2[0], tp2[1]);
    }
    ctx.stroke();
  }

  // 5. Throat rim crescent bloom
  const rimPts = [];
  const rimN = 28;
  for (let rk = 0; rk < rimN; rk += 1) {
    rimPts.push(projectTorus(p, (rk / rimN) * Math.PI * 2, Math.PI, 1.0));
  }
  ctx.beginPath();
  ctx.strokeStyle = "rgba(240, 255, 247, 0.48)";
  ctx.lineWidth = 1.5;
  for (let r2 = 0; r2 <= rimN; r2 += 1) {
    const rp = rimPts[r2 % rimN];
    if (r2 === 0) ctx.moveTo(rp[0], rp[1]);
    else ctx.lineTo(rp[0], rp[1]);
  }
  ctx.stroke();

  // 6. 136 radial flux rays + pinpoint stars
  ctx.beginPath();
  ctx.strokeStyle = "rgba(148, 231, 183, 0.42)";
  ctx.lineWidth = 0.9;
  const tipCache = [];
  for (let j = 0; j < SPIKE_COUNT; j += 1) {
    const su = spikeU[j] + torusSpin;
    const basePt = projectTorus(p, su, spikeV[j], 1.0);
    const tipPt = projectTorus(p, su, spikeV[j], spikeLen[j]);
    ctx.moveTo(basePt[0], basePt[1]);
    ctx.lineTo(tipPt[0], tipPt[1]);
    tipCache.push(tipPt);
  }
  ctx.stroke();

  for (let j2 = 0; j2 < SPIKE_COUNT; j2 += 1) {
    const tp = tipCache[j2];
    ctx.fillStyle = spikeCol[j2];
    ctx.beginPath();
    ctx.arc(tp[0], tp[1], j2 % 5 === 0 ? 2.1 : 1.4, 0, Math.PI * 2);
    ctx.fill();
  }

  // 7. Real experiments & lineage edges mapped as live constellation nodes on the torus
  const exps = (data && data.experiments) || [];
  const expCoords = new Map();
  const tonePalette = { live: "#94e7b7", warn: "#ffcf84", error: "#f28b82", quiet: "#d2ddd6" };
  exps.slice(0, 16).forEach((exp, idx) => {
    const pt = projectTorus(p, idx * 0.58 + torusSpin, ((idx * 1.17) % (Math.PI * 2)) - Math.PI, 1.05);
    expCoords.set(exp.exp_id, pt);
    const tone = toneForStatus(exp.status);
    const isFocused = exp.exp_id === focusedExpId;
    ctx.fillStyle = tonePalette[tone] || "#94e7b7";
    ctx.beginPath();
    ctx.arc(pt[0], pt[1], isFocused ? 4.4 : 2.8, 0, Math.PI * 2);
    ctx.fill();
    if (isFocused) {
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.arc(pt[0], pt[1], 8.2, 0, Math.PI * 2);
      ctx.stroke();
    }
  });

  for (const edge of ((data && data.edges) || []).slice(0, 24)) {
    const srcPt = expCoords.get(edge.src_exp_id);
    const dstPt = expCoords.get(edge.dst_exp_id);
    if (srcPt && dstPt) {
      ctx.strokeStyle = edge.relation === "PIVOTS_FROM" || edge.relation === "CONTRADICTS"
        ? "rgba(255, 207, 132, 0.52)"
        : "rgba(148, 231, 183, 0.56)";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(srcPt[0], srcPt[1]);
      ctx.lineTo(dstPt[0], dstPt[1]);
      ctx.stroke();
    }
  }

  // 8. Expanding shockwave burst when live state delta arrives
  if (torusShockwave > 0.02) {
    const ringR = p.dim * (0.24 + (1.0 - torusShockwave) * 0.42);
    ctx.strokeStyle = `rgba(148, 231, 183, ${(torusShockwave * 0.65).toFixed(3)})`;
    ctx.lineWidth = 2.0;
    ctx.beginPath();
    ctx.arc(p.cx, p.cy, ringR, 0, Math.PI * 2);
    ctx.stroke();
  }

  ctx.restore();

  const deg = (((torusSpin * 180) / Math.PI) % 360 + 360) % 360;
  text("torus-angle", deg.toFixed(1));
}

function updateTetherOverlays(data, focusedExp) {
  const container = byId("middle-tier");
  const canvas = byId("canvas-torus");
  const feedCards = byId("feed-cards");
  if (!container || !canvas || !canvas.parentElement || !feedCards) return;

  const base = container.getBoundingClientRect();
  const cRect = canvas.parentElement.getBoundingClientRect();
  const cw = Math.max(1, Math.floor(cRect.width));
  const ch = Math.max(1, Math.floor(cRect.height));
  const offX = cRect.left - base.left;
  const offY = cRect.top - base.top;
  const geom = computeTorusRightAnchors(cw, ch);

  const callBox = byId("torus-callout");
  const callPath = byId("callout-leader");
  const callNode = byId("callout-node");
  if (callBox && callPath && callNode) {
    const cr = callBox.getBoundingClientRect();
    const lx1 = cr.left + 14 - base.left;
    const ly1 = cr.bottom - base.top;
    const lx2 = offX + geom.calloutRim[0];
    const ly2 = offY + geom.calloutRim[1];
    callPath.setAttribute("d", `M ${lx1.toFixed(1)} ${ly1.toFixed(1)} L ${lx2.toFixed(1)} ${ly2.toFixed(1)}`);
    callNode.setAttribute("cx", lx2.toFixed(1));
    callNode.setAttribute("cy", ly2.toFixed(1));
  }

  // Update torus HUD overlays from real snapshot
  if (focusedExp) {
    text("tc-head", `FOCUSED · ${focusedExp.exp_id.toUpperCase()} · ${focusedExp.status}`);
    text("tc-body", shortText(focusedExp.title, 78));
    const scoreTxt = focusedExp.primary_score != null && focusedExp.benchmark_mode !== "synthetic"
      ? `SCORE ${focusedExp.primary_score.toFixed(4)}`
      : `TIER ${focusedExp.tier_reached ?? 0}`;
    text("tc-meta", `${scoreTxt} · COMMIT ${focusedExp.commit_hash || "—"} · ${focusedExp.age_sec != null ? `${duration(focusedExp.age_sec)} AGO` : "—"}`);
  } else {
    text("tc-head", "FOCUSED · NONE");
    text("tc-body", "No experiments recorded yet");
    text("tc-meta", "Run a swarm batch to seed manifold nodes");
  }

  const activeRun = (data.workflows?.runs || []).find((r) => r.state === "active") || (data.workflows?.runs || [])[0];
  text(
    "ts-line1",
    activeRun
      ? `RUN ${activeRun.run_id.slice(0, 8)} · ${activeRun.state.toUpperCase()} · ${activeRun.phase || "IDLE"}`
      : "SWARM STANDBY · NO ACTIVE BATCH"
  );
  text(
    "ts-line2",
    `DAEMON ${(data.daemon?.health || "missing").toUpperCase()} · Q:${data.queue?.running_count ?? 0}/${data.queue?.waiting ?? 0} · WT:${data.worktrees?.active_count ?? 0}`
  );
  text(
    "torus-sub-status",
    `2,800 GEODESICS · ${(data.experiments || []).length} EXP NODES · ${(data.edges || []).length} EDGES`
  );
  const foot = byId("torus-foot");
  foot.replaceChildren(
    el("span", `EXPERIMENTS ${data.database?.experiment_count ?? 0} · SYNTHESIS ${data.synthesis?.completed ?? 0}/${data.synthesis?.total ?? 0}`),
    el("span", `COMMIT ${(focusedExp?.commit_hash || "HEAD").toUpperCase()}`)
  );

  // Route Bezier umbilical cables from torus rim to top 4 feed sockets
  cachedBeziers = [];
  for (let i = 0; i < 4; i += 1) {
    const group = document.querySelector(`.tether-group[data-idx="${i}"]`);
    const dst = byId(`dst-${i}`);
    const pEl = byId(`tether-path-${i}`);
    const sEl = byId(`tether-src-${i}`);
    const hEl = byId(`tether-halo-${i}`);
    if (!group || !dst || !pEl) {
      if (group) group.setAttribute("hidden", "");
      continue;
    }
    group.removeAttribute("hidden");
    const cardTone = dst.closest(".feed-card")?.dataset.tone || "quiet";
    const cardExpId = dst.closest(".feed-card")?.dataset.expId || "";
    pEl.dataset.tone = cardTone;
    pEl.classList.toggle("is-focused", Boolean(cardExpId && cardExpId === focusedExpId));

    const anchor = geom.anchors[i];
    const dr = dst.getBoundingClientRect();
    const x1 = offX + anchor[0];
    const y1 = offY + anchor[1];
    const x2 = dr.left + dr.width * 0.5 - base.left;
    const y2 = dr.top + dr.height * 0.5 - base.top;
    const spanX = Math.max(40, x2 - x1);
    const cx1 = x1 + spanX * (0.48 + i * 0.04);
    const cx2 = x2 - spanX * (0.50 - i * 0.03);
    pEl.setAttribute(
      "d",
      `M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${cx1.toFixed(1)} ${y1.toFixed(1)}, ${cx2.toFixed(1)} ${y2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}`
    );
    if (sEl) {
      sEl.setAttribute("cx", x1.toFixed(1));
      sEl.setAttribute("cy", y1.toFixed(1));
    }
    if (hEl) {
      hEl.setAttribute("cx", x1.toFixed(1));
      hEl.setAttribute("cy", y1.toFixed(1));
    }
    cachedBeziers.push({ dotId: `tether-dot-${i}`, x1, y1, cx1, cy1: y1, cx2, cy2: y2, x2, y2 });
  }
}

function updateTetherDots(timeMs) {
  for (let i = 0; i < cachedBeziers.length; i += 1) {
    const b = cachedBeziers[i];
    const dot = byId(b.dotId);
    if (!dot) continue;
    const t = prefersReducedMotion ? 0.55 : (((timeMs * 0.00042) + i * 0.23) % 1);
    const u = 1 - t;
    const x = u * u * u * b.x1 + 3 * u * u * t * b.cx1 + 3 * u * t * t * b.cx2 + t * t * t * b.x2;
    const y = u * u * u * b.y1 + 3 * u * u * t * b.cy1 + 3 * u * t * t * b.cy2 + t * t * t * b.y2;
    dot.setAttribute("cx", x.toFixed(1));
    dot.setAttribute("cy", y.toFixed(1));
  }
}

function renderFeed(data) {
  const exps = data.experiments || [];
  const activeRun = (data.workflows?.runs || []).find((r) => r.state === "active");
  const liveBranchTargets = new Map();
  if (activeRun) {
    for (const b of activeRun.branches || []) {
      if (b.exp_id) liveBranchTargets.set(b.exp_id, b);
    }
  }

  const cardsWrap = byId("feed-cards");
  const moreWrap = byId("feed-more");
  const pill = byId("feed-count-pill");
  const linkedCount = Math.min(4, exps.length);
  pill.dataset.tone = exps.length ? "live" : "quiet";
  pill.textContent = `${linkedCount} TETHERED / ${exps.length} TOTAL`;

  if (!exps.length) {
    cardsWrap.replaceChildren(el("div", "Awaiting experiment proposals. Start /run-research-batch to stream live candidates.", "feed-empty"));
    moreWrap.hidden = true;
    moreWrap.replaceChildren();
    return;
  }

  const topFour = exps.slice(0, 4);
  const cards = topFour.map((exp, idx) => {
    const tone = toneForStatus(exp.status);
    const btn = el("button", null, `feed-card${exp.exp_id === focusedExpId ? " is-selected" : ""}`);
    btn.type = "button";
    btn.dataset.tone = tone;
    btn.dataset.expId = exp.exp_id;

    const socket = el("span", null, "dst-socket");
    socket.id = `dst-${idx}`;
    socket.setAttribute("aria-hidden", "true");

    const top = el("div", null, "fc-top");
    top.append(el("span", exp.exp_id.toUpperCase(), "fc-id"));
    const badge = el("span", exp.status, "fc-badge");
    badge.dataset.tone = tone;
    top.append(badge);
    if (newExps.has(exp.exp_id)) top.append(el("span", "NEW", "new-badge"));
    const liveBranch = liveBranchTargets.get(exp.exp_id);
    if (liveBranch) {
      const bSpan = el("span", `SLOT ${liveBranch.slot}: ${liveBranch.stage.toUpperCase()}`, "fc-badge");
      bSpan.dataset.tone = "live";
      top.append(bSpan);
    }

    const scoreBox = el("div", null, "fc-score");
    const scoreTxt = exp.benchmark_mode !== "synthetic" && exp.primary_score != null
      ? exp.primary_score.toFixed(4)
      : `T${exp.tier_reached ?? 0}`;
    scoreBox.append(
      document.createTextNode(scoreTxt),
      el("small", exp.age_sec != null ? `${duration(exp.age_sec)} ago` : "—")
    );

    const title = el("div", exp.title || exp.exp_id, "fc-title");

    const foot = el("div", null, "fc-foot");
    const chips = el("span", null, "fc-chips");
    const art = exp.artifacts || {};
    const addChip = (labelTxt, present, dim) => {
      if (!present) return;
      chips.append(el("span", labelTxt, `art-chip${dim ? " is-dim" : ""}`));
    };
    addChip(art.hypothesis_bytes ? `HYP ${(art.hypothesis_bytes / 1024).toFixed(1)}K` : "HYP", art.has_hypothesis, false);
    addChip(art.diff_bytes ? `DIFF +${art.diff_added}/-${art.diff_removed}` : "DIFF 0B", art.has_diff, !art.diff_bytes);
    addChip(art.writeup_bytes ? "SYNTH" : "WUP", art.has_writeup, false);
    addChip("ERR", art.has_error_log, false);
    if (exp.worker_attempts > 0) chips.append(el("span", `GATES ${exp.worker_attempts}`, "art-chip"));

    const hwTxt = exp.peak_vram_mb != null
      ? `${Math.round(exp.peak_vram_mb)}MB · ${exp.wall_clock_sec != null ? `${exp.wall_clock_sec.toFixed(1)}s` : "—"}`
      : (art.error_summary ? shortText(art.error_summary, 34) : `COMMIT ${exp.commit_hash || "—"}`);

    foot.append(chips, el("span", hwTxt));
    btn.append(socket, top, scoreBox, title, foot);
    btn.addEventListener("click", () => {
      focusedExpId = exp.exp_id;
      focusedTier = null;
      renderAll(latestData);
    });
    return btn;
  });
  cardsWrap.replaceChildren(...cards);

  if (exps.length > 4) {
    moreWrap.hidden = false;
    moreWrap.replaceChildren(...exps.slice(4, 14).map((exp) => {
      const chip = el("button", `${exp.exp_id} · ${exp.status}`, `more-chip${exp.exp_id === focusedExpId ? " is-selected" : ""}`);
      chip.type = "button";
      chip.addEventListener("click", () => {
        focusedExpId = exp.exp_id;
        focusedTier = null;
        renderAll(latestData);
      });
      return chip;
    }));
  } else {
    moreWrap.hidden = true;
    moreWrap.replaceChildren();
  }
}

function renderInspector(data, focusedExp) {
  const pill = byId("insp-exp-pill");
  const metricsWrap = byId("insp-metrics");
  const errBanner = byId("insp-error-banner");
  const matWrap = byId("accuracy-matrix-wrap");
  const tierButtons = document.querySelectorAll("#tier-tabs .tier-btn");

  if (!focusedExp) {
    pill.dataset.tone = "quiet";
    pill.textContent = "NONE";
    metricsWrap.replaceChildren();
    errBanner.hidden = true;
    tierButtons.forEach((btn) => { btn.disabled = true; btn.classList.remove("is-active"); });
    matWrap.replaceChildren(el("div", "No experiment selected.", "diag-rows"));
    drawLossOrReadiness(data, null, null);
    return;
  }

  const tone = toneForStatus(focusedExp.status);
  pill.dataset.tone = tone;
  pill.textContent = `${focusedExp.exp_id.toUpperCase()} · ${focusedExp.status}`;

  const tiers = focusedExp.telemetry?.tiers || {};
  const availableKeys = Object.keys(tiers);
  tierButtons.forEach((btn) => {
    const key = btn.dataset.tier;
    const has = Boolean(tiers[key]);
    btn.disabled = !has;
    btn.classList.toggle("is-active", key === focusedTier);
  });

  const activeTierObj = focusedTier ? tiers[focusedTier] : null;
  if (activeTierObj) {
    text("loss-pane-title", `${activeTierObj.name.toUpperCase()} · TRAIN vs EVAL LOSS`);
    text("matrix-pane-title", `${focusedTier.toUpperCase()} · T×T ACCURACY MATRIX`);
    const stats = [
      ["AVG ACC", activeTierObj.avg_accuracy != null ? `${(activeTierObj.avg_accuracy * 100).toFixed(1)}%` : "—"],
      ["BWT", activeTierObj.bwt != null ? activeTierObj.bwt.toFixed(4) : "—"],
      ["FORGETTING", activeTierObj.forgetting != null ? activeTierObj.forgetting.toFixed(4) : "—"],
      ["STEP / WALL", `${activeTierObj.avg_step_ms != null ? `${activeTierObj.avg_step_ms.toFixed(1)}ms` : "—"} / ${activeTierObj.duration_sec != null ? `${activeTierObj.duration_sec.toFixed(1)}s` : "—"}`],
    ];
    metricsWrap.replaceChildren(...stats.map(([k, v]) => {
      const box = el("div", null, "insp-stat");
      box.append(el("span", k), el("strong", v));
      return box;
    }));
  } else {
    text("loss-pane-title", "EXPERIMENTS · ARTIFACT & GATE PROFILE");
    text("matrix-pane-title", `${focusedExp.exp_id.toUpperCase()} · ARTIFACT & GATE AUDIT`);
    const art = focusedExp.artifacts || {};
    const stats = [
      ["STATUS", focusedExp.status],
      ["GATE FAILS", String(focusedExp.worker_attempts ?? 0)],
      ["DIFF LINES", `+${art.diff_added ?? 0} / -${art.diff_removed ?? 0}`],
      ["HYP / WUP", `${art.hypothesis_bytes ? `${(art.hypothesis_bytes / 1024).toFixed(1)}K` : "0"} / ${art.writeup_bytes ? `${(art.writeup_bytes / 1024).toFixed(1)}K` : "0"}`],
    ];
    metricsWrap.replaceChildren(...stats.map(([k, v]) => {
      const box = el("div", null, "insp-stat");
      box.append(el("span", k), el("strong", v));
      return box;
    }));
  }

  const errMsg = focusedExp.telemetry?.abort_reason || focusedExp.artifacts?.error_summary;
  errBanner.hidden = !errMsg;
  if (errMsg) errBanner.textContent = `LOG: ${errMsg}`;

  if (activeTierObj && Array.isArray(activeTierObj.task_accuracy_matrix) && activeTierObj.task_accuracy_matrix.length) {
    const mat = activeTierObj.task_accuracy_matrix;
    const cols = Math.min(6, Math.max(2, mat[0].length || 2));
    const grid = el("div", null, "acc-grid");
    grid.dataset.cols = String(cols);
    mat.forEach((row, rIdx) => {
      row.slice(0, cols).forEach((val, cIdx) => {
        const cell = el("div", cIdx > rIdx ? "·" : `${Math.round(val * 100)}`, "acc-cell");
        let bucket = "0";
        if (cIdx <= rIdx) {
          if (val >= 0.85) bucket = "5";
          else if (val >= 0.70) bucket = "4";
          else if (val >= 0.50) bucket = "3";
          else if (val >= 0.30) bucket = "2";
          else bucket = "1";
        }
        cell.dataset.bucket = bucket;
        cell.title = `After task ${rIdx + 1}, eval task ${cIdx + 1}: ${(val * 100).toFixed(1)}%`;
        grid.append(cell);
      });
    });
    matWrap.replaceChildren(grid);
  } else {
    const art = focusedExp.artifacts || {};
    const rows = [
      ["Commit hash", focusedExp.commit_hash || "—"],
      ["HYPOTHESIS.md", art.has_hypothesis ? `${art.hypothesis_bytes ?? 0} bytes` : "Missing"],
      ["candidate.diff", art.has_diff ? `${art.diff_bytes ?? 0} bytes (+${art.diff_added}/-${art.diff_removed})` : "Missing"],
      ["writeup.md", art.has_writeup ? `${art.writeup_bytes ?? 0} bytes` : "Pending synthesis"],
      ["telemetry.json", art.has_telemetry ? (availableKeys.length ? `${availableKeys.length} tiers` : "Unparsed") : "Not benchmarked"],
    ];
    const box = el("div", null, "diag-rows");
    rows.forEach(([k, v]) => {
      const r = el("div", null, "diag-row");
      r.append(el("span", k), el("strong", v));
      box.append(r);
    });
    matWrap.replaceChildren(box);
  }

  drawLossOrReadiness(data, focusedExp, activeTierObj);
}

function drawLossOrReadiness(data, focusedExp, tierObj) {
  const s = setupCanvas(byId("canvas-loss"));
  if (!s) return;
  const { ctx, w, h } = s;
  ctx.clearRect(0, 0, w, h);

  // Subtle horizontal grid
  ctx.strokeStyle = "rgba(24, 42, 39, 0.08)";
  ctx.lineWidth = 1;
  for (let i = 1; i <= 3; i += 1) {
    const gy = (h * i) / 4;
    ctx.beginPath();
    ctx.moveTo(8, gy);
    ctx.lineTo(w - 8, gy);
    ctx.stroke();
  }

  if (tierObj && ((tierObj.train_loss_curve || []).length || (tierObj.eval_loss_curve || []).length)) {
    const train = tierObj.train_loss_curve || [];
    const evalC = tierObj.eval_loss_curve || [];
    const allVals = [...train, ...evalC];
    const minV = Math.min(...allVals);
    const maxV = Math.max(minV + 1e-4, ...allVals);
    const plotL = 10;
    const plotR = w - 10;
    const plotT = 18;
    const plotB = h - 14;

    const plotCurve = (vals, color, fillAlpha) => {
      if (vals.length < 1) return;
      ctx.beginPath();
      vals.forEach((v, idx) => {
        const x = vals.length === 1 ? (plotL + plotR) * 0.5 : plotL + (idx / (vals.length - 1)) * (plotR - plotL);
        const y = plotB - ((v - minV) / (maxV - minV)) * (plotB - plotT);
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      ctx.stroke();
      if (fillAlpha && vals.length > 1) {
        ctx.lineTo(plotR, plotB);
        ctx.lineTo(plotL, plotB);
        ctx.closePath();
        ctx.fillStyle = fillAlpha;
        ctx.fill();
      }
    };

    plotCurve(train, "#00684d", "rgba(0, 104, 77, 0.12)");
    plotCurve(evalC, "#c47f09", null);

    ctx.font = '700 8.5px "IBM Plex Mono", monospace';
    ctx.fillStyle = "#00684d";
    ctx.textAlign = "left";
    ctx.fillText(`TRAIN (${train.length})`, 8, 11);
    ctx.fillStyle = "#895500";
    ctx.fillText(`EVAL (${evalC.length})`, 82, 11);
    if (tierObj.pass_threshold != null) {
      ctx.fillStyle = "#52635f";
      ctx.textAlign = "right";
      ctx.fillText(`PASS >= ${(tierObj.pass_threshold * 100).toFixed(0)}%`, w - 8, 11);
    }
    return;
  }

  // Honest fallback: draw horizontal artifact byte / stage readiness bars across latest experiments
  const exps = (data.experiments || []).slice(0, 5);
  if (!exps.length) {
    ctx.fillStyle = "#52635f";
    ctx.font = '600 10px "IBM Plex Mono", monospace';
    ctx.textAlign = "center";
    ctx.fillText("Awaiting loss telemetry or candidate artifacts", w * 0.5, h * 0.52);
    return;
  }

  const maxBytes = Math.max(4096, ...exps.map((e) => (e.artifacts?.hypothesis_bytes || 0) + (e.artifacts?.writeup_bytes || 0) + (e.artifacts?.diff_bytes || 0)));
  const rowH = Math.min(20, (h - 22) / exps.length);
  exps.forEach((exp, idx) => {
    const y = 16 + idx * rowH;
    const art = exp.artifacts || {};
    const hypW = ((art.hypothesis_bytes || 0) / maxBytes) * (w - 84);
    const wupW = ((art.writeup_bytes || 0) / maxBytes) * (w - 84);
    const diffW = ((art.diff_bytes || 0) / maxBytes) * (w - 84);
    const isSel = focusedExp && focusedExp.exp_id === exp.exp_id;

    ctx.fillStyle = isSel ? "#00684d" : "#182a27";
    ctx.font = '700 9px "IBM Plex Mono", monospace';
    ctx.textAlign = "left";
    ctx.fillText(exp.exp_id, 8, y + 10);

    let bx = 66;
    ctx.fillStyle = "rgba(0, 104, 77, 0.72)";
    ctx.fillRect(bx, y + 3, Math.max(2, hypW), 9);
    bx += hypW + 2;
    if (wupW > 0) {
      ctx.fillStyle = "rgba(29, 111, 122, 0.75)";
      ctx.fillRect(bx, y + 3, Math.max(2, wupW), 9);
      bx += wupW + 2;
    }
    if (diffW > 0) {
      ctx.fillStyle = "#c47f09";
      ctx.fillRect(bx, y + 3, Math.max(2, diffW), 9);
    }
  });
  ctx.fillStyle = "#52635f";
  ctx.font = '600 8px "IBM Plex Mono", monospace';
  ctx.textAlign = "right";
  ctx.fillText("GREEN:HYP · TEAL:WUP · AMBER:DIFF", w - 8, 10);
}

function drawTopology(data) {
  const s = setupCanvas(byId("canvas-topology"));
  if (!s) return;
  const { ctx, w, h } = s;
  ctx.clearRect(0, 0, w, h);

  const exps = data.experiments || [];
  const edges = data.edges || [];
  const runs = (data.workflows?.runs || []).slice(0, 4);
  const lit = (data.literature?.items || []).slice(0, 6);
  text("topo-pill", `${edges.length} EDGES · ${data.literature?.total ?? lit.length} LIT`);

  // Subtle architectural grid
  ctx.strokeStyle = "rgba(24, 42, 39, 0.06)";
  ctx.lineWidth = 1;
  for (let gx = 24; gx < w; gx += 32) {
    ctx.beginPath();
    ctx.moveTo(gx, 0);
    ctx.lineTo(gx, h);
    ctx.stroke();
  }
  for (let gy = 24; gy < h; gy += 32) {
    ctx.beginPath();
    ctx.moveTo(0, gy);
    ctx.lineTo(w, gy);
    ctx.stroke();
  }

  if (!exps.length && !runs.length && !lit.length) {
    ctx.fillStyle = "#52635f";
    ctx.font = '600 10.5px "IBM Plex Mono", monospace';
    ctx.textAlign = "center";
    ctx.fillText("No lineage edges or experiments in SQLite yet", w * 0.5, h * 0.52);
    return;
  }

  const pos = new Map();
  // Top row: swarm run anchors
  runs.forEach((run, idx) => {
    const x = ((idx + 1) / (runs.length + 1)) * (w - 40) + 20;
    pos.set(`run:${run.run_id}`, { x, y: 26, kind: "run", label: `RUN ${run.run_id.slice(0, 6)}`, tone: toneForStatus(run.state) });
  });
  // Bottom row: literature diamonds + dotted links to referencing experiments
  lit.forEach((item, idx) => {
    const x = ((idx + 1) / (lit.length + 1)) * (w - 60) + 30;
    pos.set(`lit:${item.lit_id}`, { x, y: h - 22, kind: "lit", label: item.lit_id, item, tone: item.category === "KNOWN_DEAD_END" ? "error" : "quiet" });
  });
  // Center band: chronological experiments (oldest left -> newest right)
  const sortedExps = [...exps].slice(0, 14).reverse();
  sortedExps.forEach((exp, idx) => {
    const x = ((idx + 1) / (sortedExps.length + 1)) * (w - 56) + 28;
    const laneOffset = sortedExps.length > 4 ? ((idx % 2 === 0 ? -1 : 1) * 20) : 0;
    const y = h * 0.52 + laneOffset;
    pos.set(exp.exp_id, { x, y, kind: "exp", label: exp.exp_id, tone: toneForStatus(exp.status), exp });
  });

  // Draw swarm run -> experiment dashed connectors
  runs.forEach((run) => {
    const rPos = pos.get(`run:${run.run_id}`);
    if (!rPos) return;
    (run.branches || []).forEach((b) => {
      const ePos = pos.get(b.exp_id);
      if (!ePos) return;
      ctx.save();
      ctx.setLineDash([4, 3]);
      ctx.strokeStyle = run.state === "active" ? "rgba(0, 104, 77, 0.55)" : "rgba(82, 99, 95, 0.35)";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(rPos.x, rPos.y + 7);
      ctx.lineTo(ePos.x, ePos.y - 9);
      ctx.stroke();
      ctx.restore();
    });
  });

  // Draw literature -> referencing experiment dotted connectors
  lit.forEach((item) => {
    const lPos = pos.get(`lit:${item.lit_id}`);
    if (!lPos) return;
    (item.linked_exp_ids || []).forEach((eid) => {
      const ePos = pos.get(eid);
      if (!ePos) return;
      ctx.save();
      ctx.setLineDash([2, 3]);
      ctx.strokeStyle = item.category === "KNOWN_DEAD_END"
        ? "rgba(161, 50, 48, 0.45)"
        : "rgba(0, 104, 77, 0.42)";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(lPos.x, lPos.y - 6);
      ctx.lineTo(ePos.x, ePos.y + 11);
      ctx.stroke();
      ctx.restore();
    });
  });

  // Draw lineage edges
  const relColors = { EXTENDS: "#00684d", COMBINES: "#1d6f7a", PIVOTS_FROM: "#c47f09", CONTRADICTS: "#a13230" };
  edges.forEach((edge) => {
    const src = pos.get(edge.src_exp_id);
    const dst = pos.get(edge.dst_exp_id);
    if (!src || !dst) return;
    ctx.strokeStyle = relColors[edge.relation] || "#00684d";
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    const mx = (src.x + dst.x) * 0.5;
    const my = Math.min(src.y, dst.y) - 22;
    ctx.moveTo(src.x, src.y);
    ctx.quadraticCurveTo(mx, my, dst.x, dst.y);
    ctx.stroke();
  });

  // Draw nodes
  const toneColor = { live: "#00684d", warn: "#c47f09", error: "#a13230", quiet: "#52635f" };
  ctx.font = '700 9px "IBM Plex Mono", monospace';
  ctx.textAlign = "center";

  for (const node of pos.values()) {
    if (node.kind === "run") {
      ctx.fillStyle = node.tone === "live" ? "#182c28" : "#6b7d78";
      ctx.beginPath();
      ctx.arc(node.x, node.y, 6, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = "#182a27";
      ctx.fillText(node.label, node.x, node.y - 10);
    } else if (node.kind === "lit") {
      ctx.fillStyle = node.tone === "error" ? "#a13230" : "#00684d";
      ctx.beginPath();
      ctx.moveTo(node.x, node.y - 6);
      ctx.lineTo(node.x + 6, node.y);
      ctx.lineTo(node.x, node.y + 6);
      ctx.lineTo(node.x - 6, node.y);
      ctx.closePath();
      ctx.fill();
      ctx.fillStyle = "#52635f";
      ctx.fillText(node.label, node.x, node.y + 15);
    } else {
      const isFocused = node.exp.exp_id === focusedExpId;
      ctx.fillStyle = "#ffffff";
      ctx.strokeStyle = toneColor[node.tone] || "#52635f";
      ctx.lineWidth = isFocused ? 2.6 : 1.8;
      ctx.beginPath();
      ctx.arc(node.x, node.y, isFocused ? 11 : 9, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();

      ctx.fillStyle = "rgba(247, 248, 245, 0.92)";
      ctx.fillRect(node.x - 24, node.y + 11, 48, 12);
      ctx.fillStyle = "#182a27";
      ctx.fillText(node.label, node.x, node.y + 20);
    }
  }
}

function renderTrace(data) {
  if (tracePaused) return;
  const combined = [...liveDeltas, ...(data.events || [])].slice(0, 60);
  text("trace-count", `${combined.length} EVENTS`);

  const list = byId("trace-log");
  if (!combined.length) {
    list.replaceChildren(el("li", "Awaiting event telemetry stream…", "trace-row"));
    return;
  }

  list.replaceChildren(...combined.map((ev) => {
    const li = el("li", null, "trace-row");
    const ageSpan = el("span", ev.age_sec != null ? duration(ev.age_sec) : "now", "trace-age");
    const kindSpan = el("span", ev.kind || "LOG", "trace-kind");
    kindSpan.dataset.tone = ev.tone || "quiet";
    const refSpan = el("span", ev.ref || "—", "trace-ref");
    const msgSpan = el("span", ev.message || "—", "trace-msg");
    msgSpan.title = ev.message || "";
    li.append(ageSpan, kindSpan, refSpan, msgSpan);
    return li;
  }));
}

function drawKernelMatrix(data) {
  const s = setupCanvas(byId("canvas-matrix"));
  if (!s) return;
  const { ctx, w, h } = s;
  ctx.clearRect(0, 0, w, h);

  const cols = ["HYP", "DIFF", "GATE", "T1", "T2", "T3", "VRAM", "WUP"];
  const exps = (data.experiments || []).slice(0, 5);
  text("matrix-pill", `${exps.length}×${cols.length} PROBES`);

  const leftPad = 62;
  const topPad = 18;
  const cellW = Math.max(12, (w - leftPad - 8) / cols.length);
  const rowH = exps.length ? Math.min(18, (h - topPad - 6) / exps.length) : 18;

  ctx.font = '700 8.5px "IBM Plex Mono", monospace';
  ctx.textAlign = "center";
  ctx.fillStyle = "#94e7b7";
  cols.forEach((lbl, cIdx) => {
    ctx.fillText(lbl, leftPad + cIdx * cellW + cellW * 0.5, 11);
  });

  if (!exps.length) {
    ctx.fillStyle = "#8da59a";
    ctx.fillText("NO MATRIX TELEMETRY RECORDED", w * 0.5, h * 0.58);
    return;
  }

  exps.forEach((exp, rIdx) => {
    const y = topPad + rIdx * rowH;
    const art = exp.artifacts || {};
    const reached = exp.tier_reached || 0;
    const cells = [
      art.has_hypothesis ? "#34d399" : "#223932",
      art.diff_bytes > 0 ? "#34d399" : (art.has_diff ? "#ffcf84" : "#223932"),
      exp.worker_attempts > 0 ? "#f28b82" : "#2a5d4c",
      reached >= 1 ? "#94e7b7" : (exp.status === "FAILED" ? "#7a2c2b" : "#223932"),
      reached >= 2 ? "#94e7b7" : "#223932",
      reached >= 3 ? "#94e7b7" : "#223932",
      exp.peak_vram_mb != null ? "#34d399" : "#223932",
      art.has_writeup ? "#94e7b7" : "#223932",
    ];

    ctx.textAlign = "left";
    ctx.fillStyle = exp.exp_id === focusedExpId ? "#94e7b7" : "#d2ddd6";
    ctx.fillText(exp.exp_id, 6, y + rowH * 0.65);

    cells.forEach((color, cIdx) => {
      ctx.fillStyle = color;
      ctx.fillRect(leftPad + cIdx * cellW + 2, y + 2, cellW - 4, Math.max(6, rowH - 4));
    });
  });
}

function renderSystemChecks(data) {
  const db = data.database || {};
  const daemon = data.daemon || {};
  const q = data.queue || {};
  const wt = data.worktrees || {};
  const synth = data.synthesis || {};
  const lit = data.literature || {};

  const checks = [
    ["SQLite DB", `${(db.health || "missing").toUpperCase()} (${db.experiment_count ?? 0})`, db.health === "ready" ? "live" : (db.health === "unavailable" ? "error" : "quiet")],
    ["Daemon HB", daemon.age_sec != null ? `${daemon.health.toUpperCase()} · ${duration(daemon.age_sec)}` : (daemon.health || "missing").toUpperCase(), daemon.health === "live" ? "live" : "warn"],
    ["GPU Queue", `${q.running_count ?? 0}R / ${q.waiting ?? 0}W / ${q.done_count ?? 0}D`, q.health === "inconsistent" ? "error" : ((q.running_count || q.waiting) ? "live" : "quiet")],
    ["Worktrees", `${wt.active_count ?? 0} ACTIVE`, (wt.active_count ?? 0) > 0 ? "warn" : "live"],
    ["Synthesis", `${synth.completed ?? 0}/${synth.total ?? 0} SAVED`, synth.errored ? "error" : (synth.pending ? "warn" : "live")],
    ["Literature", `${lit.total ?? 0} ENTRIES`, (lit.total ?? 0) > 0 ? "live" : "quiet"],
  ];

  byId("system-checks").replaceChildren(...checks.map(([name, val, tone]) => {
    const li = el("li", null, "chk-row");
    const vSpan = el("span", val, "chk-val");
    vSpan.dataset.tone = tone;
    li.append(el("span", name, "chk-name"), vSpan);
    return li;
  }));
}

function renderLiteratureBank(data) {
  const lit = data.literature || {};
  const items = lit.items || [];
  const total = lit.total ?? items.length;
  const pill = byId("lit-bank-pill");
  pill.dataset.tone = total > 0 ? "live" : "quiet";
  pill.textContent = `${total} ${total === 1 ? "REVIEW" : "REVIEWS"}`;

  const catCounts = lit.by_category || {};
  const catOrder = [
    ["KNOWN_BASELINE", "BASELINES", "live"],
    ["KNOWN_DEAD_END", "DEAD ENDS", "error"],
    ["RELATED_PRIOR_ART", "PRIOR ART", "quiet"],
  ];
  const catPills = catOrder
    .filter(([cat]) => (catCounts[cat] || 0) > 0)
    .map(([cat, lbl, tone]) => {
      const p = el("span", `${catCounts[cat]} ${lbl}`, "fc-badge");
      p.dataset.tone = tone;
      return p;
    });
  byId("lit-cat-pills").replaceChildren(...catPills);

  const grid = byId("lit-cards");
  if (!items.length) {
    grid.replaceChildren(
      el("div", "No literature reviews recorded yet. Synthesized baselines and dead ends appear here automatically.", "feed-empty")
    );
    return;
  }

  const loadedExpIds = new Set((data.experiments || []).map((e) => e.exp_id));
  grid.replaceChildren(...items.map((item) => {
    const cat = item.category || "RELATED_PRIOR_ART";
    const tone = cat === "KNOWN_DEAD_END" ? "error" : (cat === "KNOWN_BASELINE" ? "live" : "quiet");
    const card = el("article", null, "lit-tile");
    card.dataset.tone = tone;

    const head = el("div", null, "lit-tile-head");
    const headLeft = el("div", null, "lit-tile-head-left");
    headLeft.append(el("span", item.lit_id.toUpperCase(), "fc-id"));
    const catBadge = el("span", labelForStatus(cat), "fc-badge");
    catBadge.dataset.tone = tone;
    headLeft.append(catBadge);
    if (newLits.has(item.lit_id)) headLeft.append(el("span", "NEW", "new-badge"));
    const ageSpan = el("span", item.age_sec != null ? `${duration(item.age_sec)} ago` : "—", "lit-tile-age");
    head.append(headLeft, ageSpan);

    const title = el("div", item.title || item.lit_id, "lit-tile-title");
    const summary = el("div", item.summary || "No summary recorded.", "lit-tile-summary");

    const foot = el("div", null, "lit-tile-foot");
    const linksWrap = el("div", null, "lit-tile-links");
    if (item.linked_exp_ids?.length) {
      linksWrap.append(document.createTextNode("LINKS "));
      item.linked_exp_ids.forEach((eid) => {
        if (loadedExpIds.has(eid)) {
          const btn = el("button", eid, `lit-exp-btn${eid === focusedExpId ? " is-selected" : ""}`);
          btn.type = "button";
          btn.addEventListener("click", () => {
            focusedExpId = eid;
            focusedTier = null;
            renderAll(latestData);
          });
          linksWrap.append(btn);
        } else {
          linksWrap.append(el("span", eid, "art-chip"));
        }
      });
    } else {
      linksWrap.append(document.createTextNode("UNLINKED NOTE"));
    }

    foot.append(linksWrap);
    if (item.source_ref) {
      const ref = el("span", item.source_ref, "lit-tile-ref");
      ref.title = item.source_ref;
      foot.append(ref);
    }

    card.append(head, title, summary, foot);
    return card;
  }));
}

function renderNotice(data) {
  const msgs = [];
  if (disconnected) msgs.push(data ? "Connection lost. Showing the last telemetry snapshot." : "Cannot reach the dashboard. Retrying automatically.");
  if (data) {
    if (data.database?.health === "unavailable") msgs.push("Experiment database is unavailable.");
    if (data.queue?.health === "inconsistent") msgs.push("Queue tickets and SQLite statuses disagree.");
    if (data.workflows?.health === "partial") msgs.push("Some workflow snapshots could not be read.");
    if (data.queue?.running?.length && data.daemon?.health !== "live") msgs.push("Daemon heartbeat is stale during an active benchmark.");
  }
  byId("notice").hidden = !msgs.length;
  text("notice", msgs.join(" "));
}

function renderAll(data) {
  if (!data) return;
  const focusedExp = pickFocusedExperiment(data);
  renderTicker(data);
  renderLedger(data);
  renderPipeline(data);
  drawPhasePortrait(data, performance.now());
  renderFeed(data);
  renderInspector(data, focusedExp);
  drawTopology(data);
  renderTrace(data);
  drawKernelMatrix(data);
  renderSystemChecks(data);
  renderLiteratureBank(data);
  renderTorus(data);
  updateTetherOverlays(data, focusedExp);
  updateTetherDots(performance.now());
}

function animationLoop(nowMs) {
  const dt = lastAnimTime ? Math.min(0.05, (nowMs - lastAnimTime) / 1000) : 0.016;
  lastAnimTime = nowMs;

  if (!prefersReducedMotion) {
    const hasActiveRun = Boolean((latestData?.workflows?.runs || []).some((r) => r.state === "active"));
    const isRunningBench = (latestData?.queue?.running_count ?? 0) > 0;
    const speed = hasActiveRun || isRunningBench ? 0.34 : 0.16;
    torusSpin += speed * dt;
    radarSweepAngle = (radarSweepAngle + (hasActiveRun ? 1.05 : 0.55) * dt) % (Math.PI * 2);
  }
  if (torusShockwave > 0) torusShockwave = Math.max(0, torusShockwave - dt * 1.15);

  if (latestData) {
    renderTorus(latestData);
    drawPhasePortrait(latestData, nowMs);
  }
  updateTetherDots(nowMs);

  // Move pipeline SVG bus packets smoothly from x=86 to x=638
  for (let i = 0; i < pipelinePacketNodes.length; i += 1) {
    const dot = pipelinePacketNodes[i];
    const t = prefersReducedMotion ? (0.18 + i * 0.22) : (((nowMs * (pipelineActiveFlow ? 0.00038 : 0.00014)) + i * 0.25) % 1);
    dot.setAttribute("cx", (86 + t * (638 - 86)).toFixed(1));
  }

  requestAnimationFrame(animationLoop);
}

function schedule() {
  clearTimeout(refreshTimer);
  if (!document.hidden) refreshTimer = setTimeout(refresh, 3000);
}

async function refresh() {
  if (refreshing) return;
  clearTimeout(refreshTimer);
  refreshing = true;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 6000);
  try {
    const response = await fetch("/api/telemetry", { signal: controller.signal, cache: "no-store" });
    if (!response.ok) throw new Error("Telemetry snapshot unavailable");
    const data = await response.json();
    detectDeltas(data);
    latestData = data;
    disconnected = false;
    renderAll(data);
  } catch {
    disconnected = true;
  } finally {
    renderNotice(latestData);
    const stamp = latestData ? new Date(latestData.observed_at * 1000).toLocaleTimeString() : null;
    text("connection", disconnected ? (stamp ? `Offline · last seen ${stamp}` : "Disconnected") : `Updated ${stamp}`);
    byId("connection").dataset.tone = disconnected ? "warn" : "";
    clearTimeout(timeout);
    refreshing = false;
    schedule();
  }
}

byId("refresh").addEventListener("click", refresh);
byId("trace-pause").addEventListener("click", () => {
  tracePaused = !tracePaused;
  byId("trace-pause").textContent = tracePaused ? "Resume" : "Pause";
  if (!tracePaused && latestData) renderTrace(latestData);
});
document.querySelectorAll("#tier-tabs .tier-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const nextTier = btn.dataset.tier;
    if (btn.disabled || !latestData) return;
    focusedTier = nextTier;
    const exp = pickFocusedExperiment(latestData);
    renderInspector(latestData, exp);
  });
});

if (typeof ResizeObserver === "function") {
  const ro = new ResizeObserver(() => {
    if (latestData) {
      const exp = pickFocusedExperiment(latestData);
      drawTopology(latestData);
      drawKernelMatrix(latestData);
      renderInspector(latestData, exp);
      updateTetherOverlays(latestData, exp);
    }
  });
  ro.observe(byId("middle-tier"));
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) schedule();
  else refresh();
});

refresh();
requestAnimationFrame(animationLoop);
