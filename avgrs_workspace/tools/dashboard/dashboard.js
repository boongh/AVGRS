"use strict";

/* AVGRS research overview. Polls /api/telemetry and draws the lineage-focused view.
   The literature reader functions further down are carried over unchanged from the previous page. */

const byId = (id) => document.getElementById(id);
const SVG_NS = "http://www.w3.org/2000/svg";
const POLL_MS = 3000;
const litDialog = byId("lit-reader");
let latest = null;          // last good /api/telemetry payload
let model = null;           // derived graph model of `latest`
let focus = null;           // exp_id the user focused (null = best)
let shownFocus = null;      // focus the inspector last drew, to fade only on change
let refreshTimer;
let refreshing = false;
let disconnected = false;
let readerToken = 0;
const runOpen = new Map();  // run_id -> user's open/closed choice
const motion = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: no-preference)").matches : false;

/* ---------- formatting ---------- */
const names = {
  api: "API",
  impl_ready: "Ready for review", impl_failed: "Implementation failed",
  verifier_pending: "Awaiting verifier", worker_pending: "Awaiting worker",
  synthesis_pending: "Awaiting synthesis", synthesis_pending_save: "Saving synthesis",
  explore_ucb: "UCB exploration", diversity_or_prior_art: "Diversity or prior art",
  known_baseline: "Known baseline", known_dead_end: "Known dead end",
  related_prior_art: "Related prior art", in_progress: "In progress",
};
function label(value) {
  if (!value) return "—";
  const key = String(value).toLowerCase();
  if (Object.hasOwn(names, key)) return names[key];
  const words = key.replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}
function text(id, value) {
  const node = byId(id);
  if (node && node.textContent !== value) node.textContent = value;
}
function el(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value != null) node.textContent = value;
  return node;
}
function svgEl(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) node.setAttribute(k, v);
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
const fmt4 = (v) => (v == null || !Number.isFinite(Number(v)) ? "—" : Number(v).toFixed(4));
const signed4 = (v) => `${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(4)}`;
const intFmt = new Intl.NumberFormat();
const int = (v) => (v == null ? "—" : intFmt.format(v));
const dayTime = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const timeOnly = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });

function tone(status) {
  const s = String(status || "").toLowerCase();
  if (s.includes("fail") || s === "interrupted" || s === "aborted" || s === "known_dead_end") return "bad";
  if (s.includes("defer") || s === "stale" || s === "impl_ready" || s.includes("pending")) return "warn";
  if (["running", "queued", "in_progress", "active", "researching", "implementing", "verifying", "benchmarking", "synthesizing"].includes(s)) return "live";
  if (s === "completed" || s === "finished" || s === "known_baseline") return "ok";
  return "idle";
}
function pill(status) {
  const p = el("span", "av-pill", label(status));
  p.dataset.tone = tone(status);
  return p;
}
const REL = { EXTENDS: "#6fbfae", COMBINES: "#86a9d8", PIVOTS_FROM: "#d8a75c", CONTRADICTS: "#d98579" };
const relColor = (r) => REL[String(r || "").toUpperCase()] || "#6fbfae";
const CAT = { KNOWN_DEAD_END: "#d98579", KNOWN_BASELINE: "#6fbfae", RELATED_PRIOR_ART: "#86a9d8" };
const catColor = (c) => CAT[String(c || "").toUpperCase()] || "#ad9fdb";
const COL = { gold: "#e5bb55", fg: "#ebe7df", muted: "#9ba1a9", faint: "#6b727c", violet: "#ad9fdb", violetText: "#cbc1ee",
  blue: "#86a9d8", red: "#d98579", amber: "#d8a75c", teal: "#6fbfae", tealDim: "2b4743", tealHi: "6fbfae", ink: "#171b20", edge: "#363d47" };
const SUPPORTS_SCOPED_VT = typeof Element !== "undefined" && "startViewTransition" in Element.prototype;
const vtName = (prefix, id) => `${prefix}-${String(id).replace(/[^A-Za-z0-9_-]/g, "_")}`;
/* Animate a filter change. Scoped view transitions keep the rest of the page interactive; browsers with only
   document-level view transitions use those (this page has no fixed or popover layers they could cover). */
function withTransition(scopeEl, update) {
  if (!motion) { update(); return; }
  try {
    if (SUPPORTS_SCOPED_VT && scopeEl) { scopeEl.startViewTransition(update).ready.catch(() => {}); return; }
    if (document.startViewTransition) { document.startViewTransition(update).ready.catch(() => {}); return; }
  } catch { /* fall through to a plain update */ }
  update();
}
function mix(a, b, t) {
  const pa = a.match(/\w\w/g).map((h) => parseInt(h, 16));
  const pb = b.match(/\w\w/g).map((h) => parseInt(h, 16));
  return `rgb(${pa.map((v, i) => Math.round(v + (pb[i] - v) * t)).join(",")})`;
}

function rankScore(e) {
  if (!e?.real) return null;
  if (e.composite_score != null) return e.composite_score;
  const tier = e.tier_reached != null && e.tier_reached > 0 ? e.tier_reached : 1;
  return (tier - 1) + e.primary_score;
}

/* ---------- model ---------- */
function buildModel(data) {
  const exps = (data.experiments || []).map((e) => {
    const real = e.primary_score != null && e.benchmark_mode !== "synthetic" && e.status === "COMPLETED";
    const row = Object.assign({}, e, { real });
    row.rank_score = rankScore(row);
    return row;
  });
  const expById = new Map(exps.map((e) => [e.exp_id, e]));
  const parents = new Map();
  const children = new Map();
  const ensure = (id) => { if (!parents.has(id)) { parents.set(id, []); children.set(id, []); } };
  const seen = new Set();
  const edges = [];
  for (const e of data.edges || []) {
    if (!e.src_exp_id || !e.dst_exp_id || e.src_exp_id === e.dst_exp_id) continue;
    const key = `${e.src_exp_id}>${e.dst_exp_id}`;
    if (seen.has(key)) continue;
    seen.add(key);
    edges.push(e);
    ensure(e.src_exp_id); ensure(e.dst_exp_id);
    parents.get(e.dst_exp_id).push(e.src_exp_id);
    children.get(e.src_exp_id).push(e.dst_exp_id);
  }
  exps.forEach((e) => ensure(e.exp_id));
  const linked = [...parents.keys()].filter((id) => parents.get(id).length || children.get(id).length);
  let bestId = data.database?.best_exp_id || null;
  if (!bestId) {
    let best = null;
    exps.forEach((e) => { if (e.real && (!best || e.rank_score > best.rank_score)) best = e; });
    bestId = best?.exp_id || null;
  }
  const realScores = exps.filter((e) => e.real).map((e) => e.rank_score);
  return {
    data, exps, expById, edges, parents, children, bestId,
    linked: new Set(linked),
    lits: data.literature?.items || [],
    scoreMin: realScores.length ? Math.min(...realScores) : 0,
    scoreMax: realScores.length ? Math.max(...realScores) : 1,
  };
}
function focusId(m) {
  if (focus && m.expById.has(focus)) return focus;
  if (m.bestId && m.expById.has(m.bestId)) return m.bestId;
  return m.exps[0]?.exp_id || null;
}
function family(m, fid) {
  const anc = new Set();
  const walk = (id) => (m.parents.get(id) || []).forEach((p) => { if (!anc.has(p)) { anc.add(p); walk(p); } });
  if (fid) walk(fid);
  const sib = new Set();
  (m.parents.get(fid) || []).forEach((p) => (m.children.get(p) || []).forEach((c) => { if (c !== fid) sib.add(c); }));
  const kids = new Set(m.children.get(fid) || []);
  return { anc, sib, kids };
}
function primaryParent(m, id) {
  const ps = m.parents.get(id) || [];
  return ps.find((p) => m.expById.get(p)?.real) || ps[0] || null;
}
function gainOverParent(m, id) {
  const e = m.expById.get(id);
  const pid = primaryParent(m, id);
  const p = pid && m.expById.get(pid);
  if (!e?.real || !p?.real) return null;
  return { parent: pid, delta: e.rank_score - p.rank_score };
}
function setFocus(id) {
  focus = id;
  litSel = null;
  if (!model) return;
  applyGraphFocus();
  renderFocusSelect();
  renderInspector();
  applyChartFocus();
  renderExperiments();
  applyLitGraphSelection();
  renderLitPanel();
  renderLiterature();
  renderFlight();
}
function idChip(id, fid) {
  const b = el("button", "av-idchip", id);
  b.type = "button";
  if (id === fid) b.classList.add("is-focus");
  if (id === model?.bestId) b.classList.add("is-best");
  if (model?.expById.has(id)) b.addEventListener("click", (ev) => { ev.stopPropagation(); setFocus(id); });
  else { b.disabled = true; b.title = "Not in the latest experiments loaded"; }
  return b;
}

/* ---------- headline ---------- */
function renderHeadline() {
  const { data } = model;
  const db = data.database || {};
  const queue = data.queue || {};
  const best = model.bestId;
  const gain = best ? gainOverParent(model, best) : null;
  text("k-best", db.best_score != null ? fmt4(db.best_score) : "—");
  const bestRow = best && model.expById.get(best);
  const sub = byId("k-best-sub");
  sub.replaceChildren();
  if (best) {
    sub.append(el("b", null, best));
    if (bestRow?.tier_reached != null) sub.append(` · tier ${bestRow.tier_reached}`);
    if (gain) { sub.append(" · "); sub.append(el("b", gain.delta >= 0 ? "up" : "down", signed4(gain.delta))); sub.append(" vs parent"); }
  } else sub.append("No scored experiments yet");

  text("k-mean", db.mean_score != null ? fmt4(db.mean_score) : "—");
  const completed = db.status_counts?.COMPLETED;
  text("k-mean-sub", completed != null ? `${int(completed)} completed` : "");
  text("k-total", db.experiment_count != null ? int(db.experiment_count) : "—");
  text("k-total-sub", `${int(model.edges.length)} lineage links · ${int(data.literature?.total ?? model.lits.length)} papers`);

  const take = byId("takeaway");
  const parts = [];
  if (best && db.best_score != null) {
    parts.push(el("b", "gold", best), " leads at ", el("b", "gold", fmt4(db.best_score)));
    if (gain) parts.push(", ", el("b", gain.delta >= 0 ? "up" : "down", signed4(gain.delta)), " over its parent ", el("b", null, gain.parent));
    parts.push(". ");
  } else parts.push("No scored experiments yet. ");
  const running = queue.running_count ?? 0;
  const waiting = queue.waiting;
  parts.push(el("b", null, int(running)), ` ${running === 1 ? "benchmark is" : "benchmarks are"} running`);
  if (waiting != null) parts.push(" and ", el("b", null, int(waiting)), " waiting in the queue");
  if (queue.low_priority_waiting) parts.push(`, including ${int(queue.low_priority_waiting)} low-priority jobs`);
  parts.push(".");
  take.replaceChildren(...parts);
}

function renderBenchmark() {
  const { database, daemon, queue, experiments } = model.data;
  const daemonLabel = { live: "Online", stale: "Stale", missing: "No heartbeat", invalid: "Invalid", unreadable: "Unreadable" };
  text("daemon", daemonLabel[daemon.health] || "Unknown");
  byId("daemon").dataset.tone = daemon.health === "live" ? "live" : daemon.health === "missing" ? "" : "warn";
  text("daemon-age", daemon.age_sec == null ? "" : `Heartbeat ${duration(daemon.age_sec)} ago`);

  const job = queue.running?.[0];
  let current = "None";
  let detail = "";
  if (queue.running_count > 1) {
    current = `${queue.running_count} running`;
    detail = queue.running.map((item) => item.exp_id).slice(0, 3).join(", ");
  } else if (job) {
    current = job.exp_id;
    const title = experiments.find((item) => item.exp_id === job.exp_id)?.title;
    detail = [title, job.age_sec != null && `updated ${duration(job.age_sec)} ago`].filter(Boolean).join(" · ");
  } else if (database.health === "unavailable" || queue.health === "inconsistent") {
    current = "Unconfirmed";
  } else if (daemon.health === "live" && queue.health === "ready" && database.health !== "missing") {
    current = queue.waiting ? "Awaiting pickup" : "Idle";
  }
  text("running", current);
  byId("running").dataset.tone = job ? "live" : "";
  text("running-age", detail);
  const unknownQueue = queue.waiting == null || (database.health === "missing" && queue.health === "inconsistent");
  text("backlog", unknownQueue ? "Unknown" : `${queue.waiting} waiting`);
  text("wait", queue.oldest_wait_sec != null ? `Oldest wait ${duration(queue.oldest_wait_sec)}`
    : queue.waiting ? "Wait time unavailable" : queue.done_count != null ? `${int(queue.done_count)} done` : "");
}

function renderNotice() {
  const messages = [];
  const data = latest;
  if (disconnected) messages.push(data ? "Connection lost. Showing the last snapshot." : "Cannot reach the dashboard. Retrying automatically.");
  if (data) {
    const { database, queue, daemon, workflows } = data;
    if (database.health === "unavailable") messages.push("Experiment and benchmark counts are unavailable.");
    if (queue.health === "inconsistent") messages.push("Queue tickets and experiment records disagree.");
    if (queue.health === "unavailable") messages.push("Queue tickets are unreadable.");
    if (workflows.health === "partial") messages.push("Some workflow snapshots could not be read.");
    if (queue.running_count > 1) messages.push("Multiple benchmarks are marked running.");
    if (queue.running?.length && daemon.health !== "live") messages.push("The daemon heartbeat cannot confirm the recorded benchmark.");
  }
  byId("notice").hidden = !messages.length;
  text("notice", messages.join(" "));
}

/* ---------- lineage graph ---------- */
const G = { sig: null, nodes: new Map(), edges: [], pos: new Map(), root: null, tip: null, W: 0, H: 0 };

function graphSignature(m, width) {
  const nodes = [...m.linked].sort().map((id) => { const e = m.expById.get(id); return e ? `${id}:${e.status}:${e.primary_score}:${e.real}` : `${id}:ghost`; });
  return `${Math.round(width / 40)}|${m.bestId}|${nodes.join(",")}|${m.edges.map((e) => `${e.src_exp_id}>${e.dst_exp_id}:${e.relation}`).join(",")}`;
}

function renderLineage() {
  const box = byId("lineage");
  const m = model;
  text("lineage-count", m.linked.size ? `${m.linked.size} linked · ${m.edges.length} links` : "");
  renderUnlinked();
  if (!m.linked.size) {
    G.sig = null;
    const msg = el("div", "av-empty");
    msg.append(el("strong", null, model.data.database.health === "unavailable" ? "Experiment database unavailable" : "No lineage links yet"),
      el("span", null, "Links between experiments (extends, combines, pivots from, contradicts) will draw here."));
    box.replaceChildren(msg);
    return;
  }
  const sig = graphSignature(m, box.clientWidth);
  if (sig !== G.sig) buildGraph(box, m, sig);
  applyGraphFocus();
}

function buildGraph(box, m, sig) {
  const ids = [...m.linked];
  const gen = new Map();
  const visiting = new Set();
  const g = (id) => {
    if (gen.has(id)) return gen.get(id);
    if (visiting.has(id)) return 0; // cycle guard
    visiting.add(id);
    const ps = m.parents.get(id) || [];
    const v = ps.length ? Math.max(...ps.map(g)) + 1 : 0;
    visiting.delete(id);
    gen.set(id, v);
    return v;
  };
  ids.forEach(g);
  const maxG = Math.max(0, ...gen.values());
  const cols = Array.from({ length: maxG + 1 }, (_, i) => ids.filter((id) => gen.get(id) === i));
  const order = new Map();
  cols.forEach((col, i) => {
    if (i === 0) col.sort();
    else {
      const bc = new Map(col.map((id) => {
        const ps = (m.parents.get(id) || []).filter((p) => order.has(p));
        return [id, ps.length ? ps.reduce((s, p) => s + order.get(p), 0) / ps.length : 0];
      }));
      col.sort((a, b) => bc.get(a) - bc.get(b) || a.localeCompare(b));
    }
    col.forEach((id, j) => order.set(id, j - (col.length - 1) / 2));
  });

  const span = m.scoreMax - m.scoreMin || 1;
  const radius = (id) => { const e = m.expById.get(id); if (!e) return 6; return e.real ? 7 + ((e.rank_score - m.scoreMin) / span) * 8 : 8; };
  const ext = (id) => {
    const rad = radius(id);
    const isBest = id === m.bestId;
    const e = m.expById.get(id);
    const above = isBest ? 40 : (e?.real ? 18 : 6);
    return { up: Math.max(rad + (isBest ? 14 : 7), rad + above) + 4, down: Math.max(rad + (isBest ? 14 : 7), rad + 20) + 4 };
  };
  const gap = 10;
  const colH = cols.map((col) => col.reduce((s, id) => { const x = ext(id); return s + x.up + x.down; }, 0) + gap * Math.max(0, col.length - 1));
  const padX = 60, top = 46;
  const W = Math.max(box.clientWidth || 0, maxG * 120 + padX * 2, 320);
  const bodyH = Math.max(260, ...colH);
  const H = top + bodyH + 18;
  const colW = maxG ? (W - padX * 2) / maxG : 0;
  const pos = new Map();
  cols.forEach((col, i) => {
    let y = top + (bodyH - colH[i]) / 2;
    col.forEach((id) => { const x = ext(id); y += x.up; pos.set(id, { x: maxG ? padX + i * colW : W / 2, y }); y += x.down + gap; });
  });

  const root = svgEl("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img" });
  const defs = svgEl("defs");
  const glow = svgEl("filter", { id: "av-glow", x: "-100%", y: "-100%", width: "300%", height: "300%" });
  const merge = svgEl("feMerge");
  merge.append(svgEl("feMergeNode", { in: "b" }), svgEl("feMergeNode", { in: "SourceGraphic" }));
  glow.append(svgEl("feGaussianBlur", { stdDeviation: 4, result: "b" }), merge);
  defs.append(glow);
  root.append(defs);
  const guides = svgEl("g");
  for (let i = 0; i <= maxG; i++) {
    const x = maxG ? padX + i * colW : W / 2;
    guides.append(svgEl("line", { x1: x, x2: x, y1: top - 14, y2: H - 10, stroke: "rgba(255,255,255,0.04)" }));
    const t = svgEl("text", { x, y: top - 22, "text-anchor": "middle", fill: COL.faint, "font-size": 11.5 });
    t.textContent = `Gen ${i}`;
    guides.append(t);
  }
  root.append(guides);

  // Two fixed layers: a quiet base drawing of every link, and a highlight copy above it whose colour,
  // width and opacity transition on focus. Nothing is reordered in the DOM, because moving an element
  // cancels its running CSS transitions and makes the change snap.
  const baseLayer = svgEl("g");
  const hiLayer = svgEl("g");
  const link = (a, b) => { const mx = (a.x + b.x) / 2; return `M${a.x},${a.y} C${mx},${a.y} ${mx},${b.y} ${b.x},${b.y}`; };
  G.edges = m.edges.filter((e) => pos.has(e.src_exp_id) && pos.has(e.dst_exp_id)).map((e) => {
    const rel = String(e.relation || "").toUpperCase();
    const d = link(pos.get(e.src_exp_id), pos.get(e.dst_exp_id));
    const dash = rel === "CONTRADICTS" ? "3 4" : rel === "PIVOTS_FROM" ? "8 4" : null;
    baseLayer.append(svgEl("path", { d, fill: "none", stroke: COL.edge, "stroke-width": 1.2, "stroke-dasharray": dash }));
    const path = svgEl("path", { class: "av-edge-hi", d, fill: "none", stroke: relColor(rel), "stroke-width": 1.2, "stroke-dasharray": dash, opacity: 0 });
    hiLayer.append(path);
    return { path, e };
  });
  root.append(baseLayer, hiLayer);

  const nodeLayer = svgEl("g");
  const lerpFill = (e) => mix(COL.tealDim, COL.tealHi, (e.rank_score - m.scoreMin) / span);
  G.nodes = new Map();
  const drawOrder = ids.filter((id) => id !== m.bestId).concat(ids.includes(m.bestId) ? [m.bestId] : []);
  for (const id of drawOrder) {
    const p = pos.get(id);
    const e = m.expById.get(id);
    const rad = radius(id);
    const isBest = id === m.bestId;
    const g = svgEl("g", { class: e ? "av-node" : "av-node av-ghost", transform: `translate(${p.x},${p.y})` });
    if (e) { g.setAttribute("tabindex", "0"); g.setAttribute("role", "button"); }
    g.setAttribute("aria-label", e ? `${id}, ${e.title || ""}${e.real ? `, score ${fmt4(e.primary_score)}` : `, ${label(e.status)}`}` : `${id}, not in the latest experiments loaded`);
    const refs = { g, rad, isBest, e };
    if (isBest && e) {
      g.append(svgEl("circle", { r: rad + 13, fill: "rgba(229,187,85,0.08)" }));
      if (motion) g.append(svgEl("circle", { class: "av-pulse", r: rad + 7, fill: "none", stroke: COL.gold, "stroke-width": 1.2 }));
      g.append(svgEl("circle", { r: rad + 6, fill: "none", stroke: COL.gold, "stroke-width": 1.2, "stroke-opacity": 0.6 }));
    }
    refs.sring = svgEl("circle", { r: rad + 1, fill: "rgba(173,159,219,0.12)", stroke: COL.violet, "stroke-width": 1.5, opacity: 0 });
    refs.fring = svgEl("circle", { r: rad + 1, fill: "none", stroke: COL.fg, "stroke-width": 1.8, opacity: 0 });
    g.append(refs.sring, refs.fring);
    if (!e) {
      refs.core = svgEl("circle", { class: "av-core", r: rad, fill: COL.ink, stroke: COL.faint, "stroke-width": 1.4, "stroke-dasharray": "2 3" });
      g.append(refs.core);
    } else if (e.real) {
      refs.core = svgEl("circle", { class: "av-core", r: rad, fill: isBest ? COL.gold : lerpFill(e) });
      if (isBest) refs.core.setAttribute("filter", "url(#av-glow)");
      g.append(refs.core);
    } else {
      const st = String(e.status || "").toUpperCase();
      const c = { RUNNING: COL.blue, QUEUED: COL.blue, IN_PROGRESS: COL.blue, FAILED: COL.red, IMPL_FAILED: COL.red, ABORTED: COL.red, IMPL_READY: COL.amber }[st] || COL.muted;
      refs.core = svgEl("circle", { class: "av-core", r: rad, fill: COL.ink, stroke: c, "stroke-width": 1.8,
        "stroke-dasharray": st === "PROPOSED" || st === "IMPL_READY" ? "3 3" : null });
      g.append(refs.core);
      if (c === COL.red) g.append(svgEl("path", { d: "M-3,-3 L3,3 M3,-3 L-3,3", stroke: c, "stroke-width": 1.6 }));
      if (c === COL.blue) g.append(svgEl("circle", { r: 2.6, fill: c, class: motion ? "av-pulse" : null }));
    }
    refs.lid = svgEl("text", { y: rad + 15, "text-anchor": "middle", "font-size": 11, "font-family": "ui-monospace, SF Mono, Cascadia Mono, Menlo, Consolas, monospace" });
    refs.lid.textContent = id;
    g.append(refs.lid);
    if (e?.real) {
      refs.lsc = svgEl("text", { y: isBest ? -rad - 17 : -rad - 7, "text-anchor": "middle", "font-size": 10.5, "font-variant-numeric": "tabular-nums", fill: isBest ? COL.gold : COL.muted, opacity: 0 });
      refs.lsc.textContent = fmt4(e.primary_score);
      g.append(refs.lsc);
    }
    if (isBest && e) {
      const t = svgEl("text", { y: -rad - 30, "text-anchor": "middle", "font-size": 11, "font-weight": 600, fill: COL.gold });
      t.textContent = "Best";
      g.append(t);
    }
    if (e) {
      g.addEventListener("click", () => setFocus(id));
      g.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); setFocus(id); } });
    }
    g.addEventListener("mouseenter", () => showTip(id));
    g.addEventListener("focus", () => showTip(id));
    g.addEventListener("mouseleave", hideTip);
    g.addEventListener("blur", hideTip);
    nodeLayer.append(g);
    G.nodes.set(id, refs);
  }
  root.append(nodeLayer);
  G.nodeLayer = nodeLayer;
  G.tip = el("div", "av-tip");
  G.tip.hidden = true;
  G.pos = pos; G.W = W; G.H = H; G.root = root; G.sig = sig;
  box.replaceChildren(root, G.tip);
}

function showTip(id) {
  const m = model;
  const p = G.pos.get(id);
  if (!p) return;
  const e = m.expById.get(id);
  const head = el("div", "av-tip-id");
  head.append(el("span", null, id), e ? pill(e.status) : el("span", null, "not loaded"));
  const rows = [
    ["Score", e?.real ? fmt4(e.primary_score) : e?.benchmark_mode === "synthetic" ? "synthetic" : "—"],
    ["Parents", (m.parents.get(id) || []).join(", ") || "root"],
    ["Children", String((m.children.get(id) || []).length)],
  ];
  const incoming = m.edges.filter((x) => x.dst_exp_id === id);
  G.tip.replaceChildren(head, el("div", "av-tip-title", e?.title || "Older than the latest experiments loaded."),
    ...rows.map(([k, v]) => { const r = el("div", "av-tip-row"); r.append(el("span", null, k), el("span", null, v)); return r; }),
    ...(incoming.length ? [el("div", "av-tip-row", incoming.map((x) => `${label(x.relation)} ${x.src_exp_id}`).join(" · "))] : []));
  G.tip.hidden = false;
  G.tip.style.left = `${Math.min(Math.max(8, p.x + 20), G.W - 252)}px`;
  G.tip.style.top = `${Math.max(6, p.y + 150 > G.H ? p.y - 150 : p.y + 16)}px`;
}
function hideTip() { if (G.tip) G.tip.hidden = true; }

function applyGraphFocus() {
  if (!G.sig || !model) return;
  const m = model;
  const fid = focusId(m);
  const fam = family(m, fid);
  const role = (id) => id === fid ? "focus" : fam.anc.has(id) ? "anc" : fam.sib.has(id) ? "sib" : fam.kids.has(id) ? "kid" : "dim";
  const inPath = (id) => id === fid || fam.anc.has(id);
  const fParents = m.parents.get(fid) || [];
  const eRole = (e) => (inPath(e.src_exp_id) && inPath(e.dst_exp_id)) ? "path"
    : (fam.sib.has(e.dst_exp_id) && fParents.includes(e.src_exp_id)) ? "sib"
    : e.src_exp_id === fid ? "kid" : "dim";
  const style = { path: [2.6, 1], sib: [1.8, 0.9], kid: [1.6, 0.7], dim: [1.2, 0] };
  for (const { path, e } of G.edges) {
    const r = eRole(e);
    path.style.stroke = r === "sib" ? COL.violet : relColor(e.relation);
    path.style.strokeWidth = `${style[r][0]}px`;
    path.style.opacity = style[r][1];
    const dst = m.expById.get(e.dst_exp_id);
    path.classList.toggle("av-flow", r !== "dim" && ["RUNNING", "QUEUED", "IN_PROGRESS"].includes(String(dst?.status).toUpperCase()));
  }

  for (const [id, n] of G.nodes) {
    const r = role(id);
    const hi = r !== "dim" || n.isBest;
    n.g.style.opacity = r === "dim" && !n.isBest ? (n.e ? 0.4 : 0.3) : 1;
    const sr = n.rad + (r === "sib" ? 5 : 1);
    n.sring.style.opacity = r === "sib" ? 1 : 0;
    n.sring.style.r = `${sr}px`;
    const fr = n.rad + (r === "focus" ? (n.isBest ? 10 : 5) : 1);
    n.fring.style.opacity = r === "focus" ? 1 : 0;
    n.fring.style.r = `${fr}px`;
    if (n.e?.real) {
      n.core.style.stroke = r === "anc" || (r === "focus" && !n.isBest) ? COL.fg : "rgba(0,0,0,0.35)";
      n.core.style.strokeWidth = `${r === "anc" ? 1.4 : 1}px`;
    }
    n.lid.style.fill = n.isBest ? COL.gold : r === "focus" ? COL.fg : r === "sib" ? COL.violetText : hi ? COL.fg : COL.muted;
    n.lid.style.fontWeight = hi ? 600 : 400;
    if (n.lsc) n.lsc.style.opacity = hi ? 1 : 0;
  }
  G.root.setAttribute("aria-label", `Lineage graph of ${G.nodes.size} experiments. Focused: ${fid}. Best: ${m.bestId || "none"}.`);
  // Bring the focused node into view when it changes (matters when the graph scrolls on narrow screens).
  const p = G.pos.get(fid);
  const box = byId("lineage");
  if (p && G.scrolledTo !== fid) {
    const left = p.x - box.clientWidth / 2;
    const topY = p.y - box.clientHeight / 2;
    const smooth = G.scrolledTo != null && motion;
    G.scrolledTo = fid;
    if (box.scrollWidth > box.clientWidth || box.scrollHeight > box.clientHeight) box.scrollTo({ left, top: topY, behavior: smooth ? "smooth" : "auto" });
  }
}

function renderUnlinked() {
  const box = byId("unlinked");
  const fid = focusId(model);
  const loose = model.exps.filter((e) => !model.linked.has(e.exp_id));
  box.hidden = !loose.length;
  if (!loose.length) { box.replaceChildren(); return; }
  const shown = loose.slice(0, 24);
  box.replaceChildren(el("span", null, `${loose.length} without lineage links:`), ...shown.map((e) => idChip(e.exp_id, fid)),
    ...(loose.length > shown.length ? [el("span", null, `+${loose.length - shown.length} more`)] : []));
}

/* ---------- focus picker + inspector ---------- */
function renderFocusSelect() {
  const sel = byId("focus-select");
  const m = model;
  const fid = focusId(m);
  const top = m.exps.filter((e) => e.real).sort(betterFirst).slice(0, 12);
  const opts = top.map((e) => new Option(`${e.exp_id === m.bestId ? "★ " : ""}${e.exp_id} · T${tierOf(e)} · ${fmt4(e.primary_score)}`, e.exp_id));
  if (fid && !top.some((e) => e.exp_id === fid)) opts.push(new Option(fid, fid));
  const key = opts.map((o) => o.value + o.text).join("|");
  if (sel.dataset.key !== key) { sel.replaceChildren(...opts); sel.dataset.key = key; }
  if (fid) sel.value = fid;
}

function openLit(item) {
  const url = safeExternalUrl(item.external_url);
  if (item.has_cached_text) openLiteratureReader(item);
  else if (url) openExternalTab(url);
  else if (item.source_ref) openCacheLookup(item.source_ref, item.title, item.summary, item.external_url, item.external_kind);
  else showReaderDialog({ title: item.title || item.lit_id, meta: [item.lit_id, label(item.category)].join(" · "), statusText: "", bodyText: item.summary || "No summary recorded." });
}

function renderInspector() {
  const box = byId("inspector");
  const m = model;
  const fid = focusId(m);
  const e = fid && m.expById.get(fid);
  if (!e) {
    const msg = el("div", "av-empty");
    msg.append(el("strong", null, m.data.database.health === "unavailable" ? "Experiment database unavailable" : "No experiments recorded"),
      el("span", null, "Registered experiments will appear here."));
    box.replaceChildren(msg);
    shownFocus = null;
    return;
  }
  const out = [];
  const top = el("div", "av-insp-top");
  top.append(el("span", "av-insp-id", e.exp_id), pill(e.status));
  if (e.exp_id === m.bestId) top.append(el("span", "av-best-tag", "Best"));
  out.push(top, el("div", "av-insp-title", e.title || "Untitled"));

  const score = el("div", "av-insp-score");
  const big = el("span", "av-insp-big", e.real ? fmt4(e.primary_score) : e.benchmark_mode === "synthetic" ? "Synthetic" : "—");
  big.style.color = e.exp_id === m.bestId ? COL.gold : e.real ? COL.fg : COL.muted;
  score.append(big);
  const gain = gainOverParent(m, fid);
  if (gain) score.append(el("span", `av-delta ${gain.delta >= 0 ? "up" : "down"}`, signed4(gain.delta)), el("span", "av-muted", `vs ${gain.parent}`));
  out.push(score);

  const meta = el("div", "av-meta");
  [["Benchmark", label(e.benchmark_mode)], ["Tier", e.tier_reached != null ? String(e.tier_reached) : "—"], ["Gate failures", e.worker_attempts != null ? String(e.worker_attempts) : "—"],
    ["Wall clock", e.wall_clock_sec != null ? duration(e.wall_clock_sec) : "—"], ["Peak VRAM", e.peak_vram_mb != null ? `${int(Math.round(e.peak_vram_mb))} MB` : "—"],
    ["Updated", e.age_sec != null ? `${duration(e.age_sec)} ago` : "—"]]
    .forEach(([k, v]) => { const d = el("div"); d.append(el("small", null, k), el("span", null, v)); meta.append(d); });
  out.push(meta);

  const art = e.artifacts;
  if (art) {
    const flags = el("div", "av-flags");
    const flag = (on, name, bad) => { const f = el("span", `av-flag${on ? (bad ? " bad" : " on") : ""}`, name); flags.append(f); };
    flag(art.has_hypothesis, "hypothesis"); flag(art.has_diff, art.has_diff ? `diff +${art.diff_added ?? 0} −${art.diff_removed ?? 0}` : "diff");
    flag(art.has_writeup, "writeup"); flag(art.has_telemetry, "telemetry"); flag(art.has_error_log, "error log", true);
    if (e.commit_hash) flags.append(el("span", "av-flag", e.commit_hash));
    out.push(flags);
    if (art.error_summary) out.push(el("div", "av-why", art.error_summary));
  }

  const chain = [];
  let cur = fid, guard = 0;
  while (cur && guard++ < 60 && !chain.includes(cur)) { chain.unshift(cur); cur = primaryParent(m, cur); }
  const pathSec = el("div");
  pathSec.append(el("div", "av-sec", "Lineage path"));
  const path = el("div", "av-path");
  chain.forEach((id, i) => { if (i) path.append(el("i", null, "›")); path.append(idChip(id, fid)); });
  const others = (m.parents.get(fid) || []).filter((p) => p !== primaryParent(m, fid));
  if (others.length) { path.append(el("i", null, "+")); others.forEach((id) => path.append(idChip(id, fid))); }
  pathSec.append(path);
  for (const edge of m.edges.filter((x) => x.dst_exp_id === fid)) {
    const why = el("div", "av-why");
    why.append(el("b", null, `${label(edge.relation)} ${edge.src_exp_id}`));
    if (edge.rationale) why.append(` — ${edge.rationale}`);
    pathSec.append(why);
  }
  out.push(pathSec);

  const fam = family(m, fid);
  const sibSec = el("div");
  const group = [e, ...[...fam.sib].map((id) => m.expById.get(id)).filter(Boolean)];
  const ranked = group.slice().sort(betterFirst);
  const rank = ranked.findIndex((x) => x.exp_id === fid) + 1;
  sibSec.append(el("div", "av-sec", fam.sib.size ? `Siblings · #${rank} of ${group.length} from ${(m.parents.get(fid) || []).join(" + ")}` : "Siblings"));
  if (!fam.sib.size) sibSec.append(el("div", "av-muted", (m.parents.get(fid) || []).length ? "No other experiments share this parent." : "This experiment has no recorded parent."));
  else {
    const list = el("div", "av-sibs");
    const scores = ranked.filter((x) => x.real).map((x) => x.rank_score);
    const lo = Math.min(...scores) - 0.01, hi = Math.max(...scores);
    ranked.forEach((s) => {
      const row = el("button", `av-sib${s.exp_id === fid ? " is-focus" : ""}`);
      row.type = "button";
      row.title = s.title || "";
      const bar = el("span", "av-sib-bar"); const fill = el("i");
      fill.style.width = s.real && hi > lo ? `${Math.max(4, ((s.rank_score - lo) / (hi - lo)) * 100)}%` : "0";
      bar.append(fill);
      row.append(el("span", "av-sib-id", s.exp_id), bar, el("span", "av-sib-val", s.real ? `T${s.tier_reached || 1} ${fmt4(s.primary_score)}` : label(s.status)));
      row.addEventListener("click", () => setFocus(s.exp_id));
      list.append(row);
    });
    sibSec.append(list);
  }
  out.push(sibSec);

  const kids = m.children.get(fid) || [];
  const kidSec = el("div");
  kidSec.append(el("div", "av-sec", `Children · ${kids.length}`));
  const kp = el("div", "av-path");
  if (!kids.length) kp.append(el("span", "av-muted", "No experiments branch from this one yet."));
  kids.forEach((id) => kp.append(idChip(id, fid)));
  kidSec.append(kp);
  out.push(kidSec);

  const linked = m.lits.filter((l) => (l.linked_exp_ids || []).includes(fid));
  const litSec = el("div");
  litSec.append(el("div", "av-sec", `Linked literature · ${linked.length}`));
  const lc = el("div", "av-litchips");
  if (!linked.length) lc.append(el("span", "av-muted", "No literature references this experiment."));
  linked.forEach((l) => {
    const c = el("button", "av-litchip"); c.type = "button";
    const b = el("b", null, l.lit_id); b.style.color = catColor(l.category);
    c.append(b, l.title || "");
    c.addEventListener("click", () => openLit(l));
    lc.append(c);
  });
  litSec.append(lc);
  out.push(litSec);

  if (shownFocus && shownFocus !== fid && motion) out.forEach((n, i) => { n.classList.add("av-fade"); n.style.animationDelay = `${i * 35}ms`; });
  shownFocus = fid;
  box.replaceChildren(...out);
}

/* ---------- score over time ---------- */
/* Rank like the server: highest tier reached first, then score. */
const tierOf = (e) => Number(e.tier_reached) || 0;
const betterFirst = (a, b) => (Number(!!b.real) - Number(!!a.real)) || (tierOf(b) - tierOf(a)) || ((b.real ? b.primary_score : 0) - (a.real ? a.primary_score : 0));
function tierDot(dot, tier, color) {
  // Tier 3 and up filled, tier 2 a ring, tier 1 or none a small hollow dot.
  if (tier >= 3) { dot.style.fill = color; dot.style.stroke = COL.ink; dot.style.strokeWidth = "1.5px"; return 5; }
  if (tier === 2) { dot.style.fill = COL.ink; dot.style.stroke = color; dot.style.strokeWidth = "1.8px"; return 4.5; }
  dot.style.fill = COL.ink; dot.style.stroke = color; dot.style.strokeWidth = "1.2px"; return 3;
}
function tierLine(line, tier, maxTier) {
  line.style.stroke = COL.gold;
  line.style.strokeWidth = `${tier >= maxTier ? 1.8 : 1.4}px`;
  line.style.strokeOpacity = tier >= maxTier ? 1 : 0.7;
  if (tier < maxTier) line.setAttribute("stroke-dasharray", tier === maxTier - 1 ? "5 4" : "2 4");
}
function renderChartLegend() {
  const box = byId("progress-legend");
  if (box.childElementCount) return;
  const item = (draw, text) => {
    const s = el("span");
    const svg = svgEl("svg", { width: 26, height: 12 });
    draw(svg);
    s.append(svg, text);
    return s;
  };
  const dot = (tier) => (svg) => { const c = svgEl("circle", { cx: 13, cy: 6 }); svg.append(c); c.setAttribute("r", tierDot(c, tier, COL.teal)); };
  const line = (tier) => (svg) => { const l = svgEl("line", { x1: 1, x2: 25, y1: 6, y2: 6 }); svg.append(l); tierLine(l, tier, 3); };
  box.replaceChildren(item(dot(3), "Tier 3"), item(dot(2), "Tier 2"), item(dot(1), "Tier 1"),
    item(line(3), "Best so far"), item(line(2), "Best so far, held by a lower tier"));
}

const C = { sig: null, dots: [], root: null, tip: null };
function renderProgress() {
  const box = byId("progress");
  renderChartLegend();
  const rows = model.exps.filter((e) => e.real && e.created_at_epoch != null).sort((a, b) => a.created_at_epoch - b.created_at_epoch);
  if (!rows.length) {
    C.sig = null;
    const msg = el("div", "av-empty"); msg.append(el("strong", null, "No scored experiments yet"), el("span", null, "Completed benchmarks will plot here."));
    box.replaceChildren(msg);
    byId("best-changes-wrap").hidden = true;
    return;
  }
  const W = Math.max(box.clientWidth || 0, 280), H = 260;
  const sig = `${W}|${model.bestId}|${rows.map((r) => `${r.exp_id}:${r.primary_score}:${tierOf(r)}:${r.created_at_epoch}`).join(",")}`;
  if (sig !== C.sig) {
    // Best so far, tier first then score, one segment per experiment that held it.
    let champ = null;
    const segs = [];
    rows.forEach((r) => {
      if (!champ || tierOf(r) > tierOf(champ) || (tierOf(r) === tierOf(champ) && r.primary_score > champ.primary_score)) {
        const prev = segs[segs.length - 1];
        if (prev) prev.t1 = r.created_at_epoch;
        segs.push({ e: r, tier: tierOf(r), score: r.primary_score, t0: r.created_at_epoch, t1: null, prev: prev || null });
        champ = r;
      }
      r._champ = champ;
    });
    const maxTier = Math.max(...rows.map(tierOf));
    const m = { t: 30, r: 18, b: 28, l: 56 };
    const t0 = rows[0].created_at_epoch, t1 = rows[rows.length - 1].created_at_epoch;
    const tpad = (t1 - t0) * 0.03 || 1800;
    const xMax = t1 + tpad;
    segs[segs.length - 1].t1 = xMax;
    const x = (t) => m.l + ((t - (t0 - tpad)) / (xMax - (t0 - tpad))) * (W - m.l - m.r);
    const lo = Math.min(...rows.map((r) => r.primary_score)), hi = Math.max(...rows.map((r) => r.primary_score));
    const pad = (hi - lo) * 0.12 || 0.01;
    const y = (v) => H - m.b - ((v - (lo - pad)) / ((hi + pad) - (lo - pad))) * (H - m.b - m.t);
    const root = svgEl("svg", { width: W, height: H, role: "img",
      "aria-label": "Score of each scored experiment over time, by tier reached, with the best so far ranked by tier then score." });
    for (let i = 0; i <= 4; i++) {
      const v = (lo - pad) + (((hi + pad) - (lo - pad)) * i) / 4;
      root.append(svgEl("line", { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v), stroke: "rgba(255,255,255,0.045)" }));
      const t = svgEl("text", { x: m.l - 8, y: y(v) + 4, "text-anchor": "end", class: "ax" }); t.textContent = v.toFixed(3); root.append(t);
    }
    const long = (t1 - t0) > 86400;
    const ticks = Math.max(1, Math.floor((W - m.l - m.r) / (long ? 170 : 110)));
    for (let i = 0; i <= ticks; i++) {
      const t = (t0 - tpad) + ((xMax - (t0 - tpad)) * i) / ticks;
      const half = long ? 52 : 24;
      const lab = svgEl("text", { x: Math.min(Math.max(x(t), m.l + half), W - m.r - half), y: H - 8, "text-anchor": "middle", class: "ax" });
      lab.textContent = (long ? dayTime : timeOnly).format(t * 1000);
      root.append(lab);
    }
    const lineLayer = svgEl("g");
    segs.forEach((s) => {
      if (s.prev) lineLayer.append(svgEl("line", { x1: x(s.t0), x2: x(s.t0), y1: y(s.prev.score), y2: y(s.score), stroke: COL.gold, "stroke-width": 1.2, "stroke-opacity": 0.6 }));
      const seg = svgEl("line", { x1: x(s.t0), x2: x(s.t1), y1: y(s.score), y2: y(s.score) });
      tierLine(seg, s.tier, maxTier);
      lineLayer.append(seg);
      if (s.prev && s.tier > s.prev.tier && W >= 520) {
        const note = svgEl("text", { class: "tier-note", x: Math.min(x(s.t0) + 6, W - m.r - 150), y: Math.max(12, Math.min(y(s.score), y(s.prev.score)) - 8) });
        note.textContent = `Tier ${s.tier} takes over${s.score < s.prev.score ? ", score drops" : ""}`;
        lineLayer.append(note);
      }
    });
    root.append(lineLayer);
    const tip = el("div", "av-tip"); tip.hidden = true;
    const champs = new Set(segs.map((s) => s.e.exp_id));
    C.dots = rows.map((r) => {
      const dot = svgEl("circle", { class: "dot", cx: x(r.created_at_epoch), cy: y(r.primary_score), r: 4 });
      dot.addEventListener("mouseenter", () => {
        const head = el("div", "av-tip-id"); head.append(el("span", null, r.exp_id), el("span", null, `Tier ${tierOf(r)}`));
        const row = (k, v) => { const d = el("div", "av-tip-row"); d.append(el("span", null, k), el("span", null, v)); return d; };
        tip.replaceChildren(head, el("div", "av-tip-title", r.title || ""), row("Score", fmt4(r.primary_score)),
          row("Best so far", `${r._champ.exp_id} · tier ${tierOf(r._champ)} · ${fmt4(r._champ.primary_score)}`));
        tip.hidden = false;
        tip.style.left = `${Math.min(Math.max(4, x(r.created_at_epoch) + 12), W - 252)}px`;
        tip.style.top = `${Math.max(4, y(r.primary_score) - 96)}px`;
      });
      dot.addEventListener("mouseleave", () => { tip.hidden = true; });
      dot.addEventListener("click", () => setFocus(r.exp_id));
      root.append(dot);
      return { dot, id: r.exp_id, tier: tierOf(r), champ: champs.has(r.exp_id) };
    });
    C.sig = sig; C.root = root;
    box.replaceChildren(root, tip);
    renderBestChanges(segs);
  }
  applyChartFocus();
}
function renderBestChanges(segs) {
  const wrap = byId("best-changes-wrap");
  const list = byId("best-changes");
  wrap.hidden = segs.length < 2;
  list.replaceChildren(...segs.slice().reverse().slice(0, 9).map((s) => {
    const li = el("li", "av-change");
    li.tabIndex = 0;
    const d = new Date(s.t0 * 1000);
    const when = el("span", "av-change-when");
    when.append(new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" }).format(d), document.createElement("br"), timeOnly.format(d));
    const who = el("span", "av-change-who");
    who.append(el("code", null, s.e.exp_id), s.prev ? ` replaced ${s.prev.e.exp_id}` : " first scored", el("span", `av-tier${s.tier >= 3 ? " top" : ""}`, `Tier ${s.tier}`));
    const why = el("span", "av-change-why");
    if (!s.prev) why.append(`Score ${fmt4(s.score)}`);
    else {
      const delta = s.score - s.prev.score;
      why.append(s.tier > s.prev.tier ? `Reached tier ${s.tier}, up from ${s.prev.tier}. Score ` : `Higher score at tier ${s.tier}: `,
        el("span", delta >= 0 ? "up" : "down", signed4(delta)));
    }
    li.append(when, who, why);
    const go = () => setFocus(s.e.exp_id);
    li.addEventListener("click", go);
    li.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); go(); } });
    return li;
  }));
}
function applyChartFocus() {
  if (!C.sig || !model) return;
  const fid = focusId(model);
  const fam = family(model, fid);
  for (const { dot, id, tier, champ } of C.dots) {
    const isBest = id === model.bestId;
    const color = isBest ? COL.gold : id === fid ? COL.fg : fam.sib.has(id) ? COL.violet : fam.anc.has(id) ? COL.teal : champ ? COL.muted : "#4a525d";
    const base = tierDot(dot, tier, color);
    const r = base + (isBest || id === fid ? 1.5 : fam.sib.has(id) ? 0.8 : 0);
    dot.style.r = `${r}px`;
    // No DOM reordering here: moving the dot would cancel its transition and make it jump.
  }
}

/* ---------- in flight ---------- */
const FLIGHT = [
  { status: "PROPOSED", label: "Proposed" },
  { status: "IN_PROGRESS", label: "Implementing" },
  { status: "IMPL_READY", label: "Review" },
  { status: "QUEUED", label: "Queued" },
  { status: "RUNNING", label: "Benchmark" },
];
const flightRows = new Map(); // exp_id -> row parts, reused so stage changes animate instead of redrawing
function branchFor(id) {
  let found = null;
  for (const run of model.data.workflows?.runs || []) {
    const br = (run.branches || []).find((b) => b.exp_id === id);
    if (br && (!found || (run.state === "active" && found.run.state !== "active"))) found = { run, br };
  }
  return found;
}
function flightRow(id) {
  if (flightRows.has(id)) return flightRows.get(id);
  const row = el("button", "av-flight-row");
  row.type = "button";
  row.dataset.id = id;
  const who = el("span", "av-flight-who");
  const idEl = el("span", "av-flight-id", id);
  const titleEl = el("span", "av-flight-title");
  who.append(idEl, titleEl);
  const stepsWrap = el("span");
  const steps = el("span", "av-steps");
  const stepEls = FLIGHT.map(() => el("span", "av-step"));
  steps.append(...stepEls);
  const stepLabel = el("span", "av-step-label");
  stepsWrap.append(steps, stepLabel);
  const now = el("span", "av-flight-now");
  const state = el("span", "av-flight-state");
  const detail = el("span", "av-flight-detail");
  now.append(state, detail);
  row.append(who, stepsWrap, now);
  row.addEventListener("click", () => setFocus(id));
  const parts = { row, idEl, titleEl, stepEls, stepLabel, state, detail };
  flightRows.set(id, parts);
  return parts;
}
function renderFlight() {
  const box = byId("flight");
  const m = model;
  const { queue = {}, daemon = {}, config = {}, worktrees = {} } = m.data;
  const fid = focusId(m);
  const order = FLIGHT.map((s) => s.status);
  const tickets = queue.pending_tickets || [];
  const active = m.exps.filter((e) => order.includes(String(e.status).toUpperCase()))
    .sort((a, b) => order.indexOf(String(b.status).toUpperCase()) - order.indexOf(String(a.status).toUpperCase())
      || (String(a.status).toUpperCase() === "QUEUED" ? tickets.findIndex((t) => t.exp_id === a.exp_id) - tickets.findIndex((t) => t.exp_id === b.exp_id) : 0)
      || (b.age_sec ?? 0) - (a.age_sec ?? 0));
  text("flight-count", active.length ? `${active.length}` : "");
  byId("flight-head").hidden = !active.length;
  if (!active.length) {
    flightRows.clear();
    const msg = el("div", "av-empty");
    msg.append(el("strong", null, "Nothing in flight"), el("span", null, "Proposed experiments show up here as soon as a research batch starts."));
    box.replaceChildren(msg);
    return;
  }
  const maxAttempts = config.max_worker_attempts;
  const keep = new Set(active.map((e) => e.exp_id));
  for (const id of [...flightRows.keys()]) if (!keep.has(id)) { flightRows.get(id).row.remove(); flightRows.delete(id); }
  box.querySelectorAll(":scope > .av-empty").forEach((n) => n.remove());

  active.forEach((e, i) => {
    const p = flightRow(e.exp_id);
    const st = String(e.status).toUpperCase();
    const idx = order.indexOf(st);
    const found = branchFor(e.exp_id);
    const running = st === "RUNNING";
    const stalled = running && daemon.health !== "live";
    const fails = e.worker_attempts ?? 0;
    const failTone = maxAttempts && fails >= maxAttempts - 1 ? "bad" : fails ? "warn" : null;
    p.titleEl.textContent = e.title || "Untitled";
    p.titleEl.title = e.title || "";
    p.row.classList.toggle("is-focus", e.exp_id === fid);
    p.stepEls.forEach((s, k) => {
      s.classList.toggle("done", k < idx);
      s.classList.toggle("cur", k === idx);
      s.classList.toggle("live", k === idx && running && !stalled);
      s.classList.toggle("warn", k === idx && stalled);
    });
    p.stepLabel.textContent = FLIGHT[idx].label;

    const forTime = e.age_sec != null ? ` for ${duration(e.age_sec)}` : "";
    let stateText;
    if (running) {
      const job = (queue.running || []).find((r) => r.exp_id === e.exp_id);
      stateText = stalled ? "Benchmark not confirmed" : `Benchmarking${job?.age_sec != null ? ` for ${duration(job.age_sec)}` : forTime}`;
    } else if (st === "QUEUED") {
      const pos = tickets.findIndex((t) => t.exp_id === e.exp_id);
      const ticket = tickets[pos];
      stateText = `${pos >= 0 ? `${ordinal(pos + 1)} in queue` : "Queued"}${ticket?.age_sec != null ? `, waiting ${duration(ticket.age_sec)}` : forTime}`;
      if (ticket?.benchmark_priority === "low") stateText += " · low priority";
    } else if (st === "IMPL_READY") stateText = `Ready for review${forTime}`;
    else if (st === "IN_PROGRESS") stateText = `${found?.br?.stage ? label(found.br.stage) : "Implementing"}${forTime}`;
    else stateText = `${found?.br?.stage ? label(found.br.stage) : "Proposed"}${forTime}`;
    p.state.textContent = stateText;
    p.state.classList.toggle("warn", stalled);
    p.state.title = stalled ? "Marked running, but the benchmark daemon's heartbeat isn't live." : "";

    const bits = [];
    if (found) bits.push(document.createTextNode(`S${found.br.slot ?? "?"}${found.br.strategy ? ` · ${label(found.br.strategy)}` : ""}`));
    if (fails) {
      const f = el("span", failTone, `${fails}${maxAttempts ? ` of ${maxAttempts}` : ""} gate ${fails === 1 && !maxAttempts ? "failure" : "failures"}`);
      bits.push(f);
    }
    if ((worktrees.ids || []).includes(e.exp_id)) bits.push(document.createTextNode("worktree"));
    const art = e.artifacts;
    if (art?.has_diff) bits.push(document.createTextNode(`diff +${art.diff_added ?? 0} −${art.diff_removed ?? 0}`));
    else if (art?.has_hypothesis) bits.push(document.createTextNode("hypothesis written"));
    const parts = [];
    bits.forEach((b, k) => { if (k) parts.push(" · "); parts.push(b); });
    p.detail.replaceChildren(...parts);
    p.row.setAttribute("aria-label", `${e.exp_id}, ${e.title || ""}. ${FLIGHT[idx].label} stage. ${stateText}.`);

    if (box.children[i] !== p.row) box.insertBefore(p.row, box.children[i] || null);
  });
}
function ordinal(n) {
  const s = ["th", "st", "nd", "rd"], v = n % 100;
  return n + (s[(v - 20) % 10] || s[v] || s[0]);
}

/* ---------- swarms ---------- */
const STAGES = [
  (s) => s.includes("research") || s === "proposed",
  (s) => s.includes("implement") || s.includes("worker"),
  (s) => s.includes("verif") || s === "impl_ready",
  (s) => s.includes("bench") || s === "queued" || s === "running",
  (s) => s.includes("synth"),
];
function stageIndex(stage) {
  const s = String(stage || "").toLowerCase();
  if (["done", "finished", "completed"].includes(s)) return STAGES.length;
  const i = STAGES.findIndex((test) => test(s));
  return i;
}
function renderRuns() {
  const box = byId("swarms");
  const { workflows } = model.data;
  const runs = workflows.runs || [];
  text("swarm-count", runs.length ? `${runs.length} recent` : "");
  if (!runs.length) {
    const unavailable = ["unavailable", "partial"].includes(workflows.health);
    const msg = el("div", "av-empty");
    msg.append(el("strong", null, unavailable ? "Workflow state unavailable" : "No swarms recorded"), el("span", null, unavailable ? "Retrying on the next refresh." : "Start a research batch to see its branches here."));
    box.replaceChildren(msg);
    return;
  }
  const fid = focusId(model);
  box.replaceChildren(...runs.map((run) => {
    const det = el("details", "av-run");
    det.open = runOpen.has(run.run_id) ? runOpen.get(run.run_id) : run.state === "active";
    det.addEventListener("toggle", () => runOpen.set(run.run_id, det.open));
    const sum = el("summary");
    const name = el("span", "av-run-name");
    name.append(el("strong", null, `${label(run.harness)} · ${run.run_id.slice(0, 8)}`),
      el("small", null, [run.mode && label(run.mode), run.phase, `${run.branch_count} ${run.branch_count === 1 ? "branch" : "branches"}`, `${duration(run.age_sec)} ago`].filter(Boolean).join(" · ")));
    name.title = run.run_id;
    const failures = run.evidence_failures || [];
    if (failures.length) name.append(el("small", "av-evidence-error", "Evidence handoff failed"));
    sum.append(name, pill(run.state));
    det.append(sum);
    const stopped = ["stale", "failed", "interrupted", "deferred"].includes(run.state);
    const slots = el("div", "av-slots");
    run.branches.forEach((br) => {
      const slot = el("div", "av-slot");
      const main = el("div", "av-slot-main");
      const line = el("div", "av-slot-line");
      const exp = br.exp_id && model.expById.get(br.exp_id);
      const left = el("span");
      if (br.exp_id) left.append(idChip(br.exp_id, fid), " ");
      left.append(exp?.title || (br.strategy ? label(br.strategy) : br.exp_id ? "" : "No experiment yet"));
      left.title = [br.exp_id, exp?.title, br.strategy && label(br.strategy)].filter(Boolean).join(" · ");
      const stage = el("span", "av-stage", stopped ? `Last seen · ${label(br.stage)}` : label(br.stage));
      stage.dataset.tone = stopped ? "idle" : tone(br.stage);
      line.append(left, stage);
      const pipe = el("div", `av-pipe${stopped ? " stopped" : ""}`);
      const ci = stageIndex(br.stage);
      for (let i = 0; i < STAGES.length; i++) pipe.append(el("i", i < ci ? "done" : i === ci ? "cur" : null));
      main.append(line, pipe);
      slot.append(el("span", "av-slot-n", `S${br.slot ?? "?"}`), main);
      slots.append(slot);
    });
    det.append(slots);
    for (const message of failures) det.append(el("p", "av-evidence-error", message));
    if (run.branch_count !== run.branches.length || run.branch_count === 0) {
      det.append(el("p", "av-limit", run.branch_count === 0 ? "No branches recorded." : `Showing ${run.branches.length} of ${run.branch_count} branches`));
    }
    return det;
  }));
}

/* ---------- experiments table ---------- */
function updateStatusFilter() {
  const select = byId("status-filter");
  const chosen = select.value;
  const states = [...new Set(model.exps.map((row) => row.status))];
  if (chosen && !states.includes(chosen)) states.push(chosen);
  states.sort();
  const key = states.join("|");
  if (select.dataset.states !== key) {
    select.replaceChildren(new Option("All statuses", ""), ...states.map((s) => new Option(label(s), s)));
    select.value = chosen;
    select.dataset.states = key;
  }
}
function renderExperiments() {
  updateStatusFilter();
  const m = model;
  const chosen = byId("status-filter").value;
  const rows = m.exps.filter((e) => !chosen || e.status === chosen);
  const fid = focusId(m);
  const fam = family(m, fid);
  const span = m.scoreMax - m.scoreMin || 1;
  const body = byId("experiments");
  if (!rows.length) {
    const td = el("td", "av-empty", m.data.database.health === "unavailable" ? "Experiment database unavailable. Retrying on the next refresh."
      : chosen ? "No experiments with this status." : "No experiments recorded.");
    td.colSpan = 8;
    const tr = el("tr"); tr.append(td); body.replaceChildren(tr);
  } else {
    body.replaceChildren(...rows.map((e) => {
      const tr = el("tr");
      tr.style.viewTransitionName = vtName("exp", e.exp_id);
      if (e.exp_id === fid) tr.classList.add("is-focus");
      if (e.exp_id === m.bestId) tr.classList.add("is-best");
      else if (fam.sib.has(e.exp_id)) tr.classList.add("is-sib");
      const st = el("td"); st.append(pill(e.status));
      const bench = el("td", null, e.benchmark_mode === "unknown" ? "Unverified" : label(e.benchmark_mode));
      if (e.tier_reached > 0 && e.benchmark_mode !== "synthetic") bench.append(el("small", null, `Tier ${e.tier_reached}`));
      const score = el("td", "num");
      if (e.real) {
        const wrap = el("span", "av-score"); const bar = el("i"); const s = el("s");
        s.style.width = `${Math.max(4, ((e.rank_score - m.scoreMin) / span) * 100)}%`;
        if (e.exp_id === m.bestId) { s.style.background = COL.gold; score.style.color = COL.gold; }
        bar.append(s); wrap.append(bar, el("span", null, fmt4(e.primary_score))); score.append(wrap);
      } else score.textContent = "—";
      tr.append(el("td", "mono", e.exp_id), el("td", "tt", e.title || ""), el("td", "mono", primaryParent(m, e.exp_id) || "—"), st, bench, score,
        el("td", "num", e.worker_attempts ?? "—"), el("td", "num", e.age_sec == null ? "—" : `${duration(e.age_sec)} ago`));
      tr.addEventListener("click", () => setFocus(e.exp_id));
      return tr;
    }));
  }
  const total = m.data.database.experiment_count;
  const clipped = total > m.exps.length;
  let count = total > 0 ? `${int(total)} total` : "";
  if (clipped || chosen) count = `${rows.length} shown · ${total ?? "—"} total${clipped ? ` · latest ${m.exps.length} loaded, active first` : ""}`;
  text("experiment-count", count);
}

/* ---------- literature graph ---------- */
let litSel = null; // lit_id the user picked; null follows the focused experiment
const LIT_CAT = { KNOWN_BASELINE: "Known baseline", KNOWN_DEAD_END: "Known dead end", RELATED_PRIOR_ART: "Related prior art" };
const LIT_REL = {
  EXTENDS: { color: "#9ba1a9", width: 1.7, dash: null, out: "Extends", in: "Extended by" },
  CITES: { color: "#5a626d", width: 1.1, dash: null, out: "Cites", in: "Cited by" },
  CONTRADICTS: { color: "#d98579", width: 1.5, dash: "5 4", out: "Contradicts", in: "Contradicted by" },
  COMPLEMENTS: { color: "#ad9fdb", width: 1.5, dash: "2 3", out: "Complements", in: "Complemented by" },
};
const litRel = (r) => LIT_REL[String(r || "").toUpperCase()] || LIT_REL.CITES;
const LG = { sig: null, nodes: new Map(), edges: [], pos: new Map(), tip: null, W: 0, H: 0 };

function litModel() {
  if (!model) return null;
  const items = model.lits;
  const byId = new Map(items.map((l) => [l.lit_id, l]));
  const seen = new Set();
  const edges = [];
  for (const e of model.data.literature?.edges || []) {
    if (!e.src_lit_id || !e.dst_lit_id || e.src_lit_id === e.dst_lit_id) continue;
    const k = `${e.src_lit_id}>${e.dst_lit_id}>${e.relation}`;
    if (seen.has(k)) continue;
    seen.add(k);
    edges.push(e);
  }
  const deg = new Map();
  edges.forEach((e) => { deg.set(e.src_lit_id, (deg.get(e.src_lit_id) || 0) + 1); deg.set(e.dst_lit_id, (deg.get(e.dst_lit_id) || 0) + 1); });
  const ids = [...deg.keys()].sort();
  return { items, byId, edges, deg, ids };
}
function litNeighbours(L, id) {
  const s = new Set([id]);
  L.edges.forEach((e) => { if (e.src_lit_id === id) s.add(e.dst_lit_id); if (e.dst_lit_id === id) s.add(e.src_lit_id); });
  return s;
}
function litSelected(L) {
  if (litSel && L.deg.has(litSel)) return litSel;
  if (!L.ids.length) return null;
  // Follow the focused experiment: its own papers first, then its family's, then the most-connected paper.
  const fid = focusId(model);
  const fam = family(model, fid);
  const pick = (pool) => pool.filter((id) => L.deg.has(id)).sort((a, b) => L.deg.get(b) - L.deg.get(a) || a.localeCompare(b))[0];
  const own = L.items.filter((l) => (l.linked_exp_ids || []).includes(fid)).map((l) => l.lit_id);
  const famIds = new Set([...fam.anc, ...fam.sib]);
  const kin = L.items.filter((l) => (l.linked_exp_ids || []).some((x) => famIds.has(x))).map((l) => l.lit_id);
  return pick(own) || pick(kin) || pick(L.ids);
}
function selectPaper(id) {
  litSel = id;
  applyLitGraphSelection();
  renderLitPanel();
  renderLiterature();
}
function litSwatch(svg, relation, w = 26) {
  const s = litRel(relation);
  svg.append(svgEl("line", { x1: 1, x2: w - 6, y1: 6, y2: 6, stroke: s.color, "stroke-width": s.width, "stroke-dasharray": s.dash }));
  svg.append(svgEl("path", { d: `M${w - 8},2.5 L${w - 2},6 L${w - 8},9.5 Z`, fill: s.color }));
}
function renderLitLegend() {
  const box = byId("litgraph-legend");
  if (box.childElementCount) return;
  const items = [];
  Object.entries(LIT_CAT).forEach(([k, v]) => {
    const s = el("span"); const svg = svgEl("svg", { width: 12, height: 12 });
    svg.append(svgEl("circle", { cx: 6, cy: 6, r: 5, fill: catColor(k) }));
    s.append(svg, v); items.push(s);
  });
  Object.entries(LIT_REL).forEach(([k, v]) => {
    const s = el("span"); const svg = svgEl("svg", { width: 26, height: 12 });
    litSwatch(svg, k); s.append(svg, v.out); items.push(s);
  });
  const g = el("span"); const gs = svgEl("svg", { width: 12, height: 12 });
  gs.append(svgEl("circle", { cx: 6, cy: 6, r: 4.5, fill: "none", stroke: COL.faint, "stroke-width": 1.4, "stroke-dasharray": "2 2" }));
  g.append(gs, "Not loaded"); items.push(g);
  box.replaceChildren(...items);
}

/* Deterministic force layout: same input, same picture; computed once, so the graph sits still.
   Forces scale with the box (k = ideal spacing), so the graph fills the space it has. */
function litLayout(L, W, H) {
  const n = L.ids.length;
  const padX = 40, padTop = 28, padBottom = 36;
  const k = Math.max(60, Math.sqrt(((W - 2 * padX) * (H - padTop - padBottom)) / Math.max(n, 1)) * 0.55);
  const P = L.ids.map((id, i) => {
    const a = i * 2.39996, rr = Math.sqrt((i + 0.5) / n);
    return { id, r: 7 + 2.2 * Math.sqrt(L.deg.get(id)), x: W / 2 + Math.cos(a) * rr * (W / 2 - padX), y: H / 2 + Math.sin(a) * rr * (H / 2 - padBottom), dx: 0, dy: 0 };
  });
  const idx = new Map(P.map((p, i) => [p.id, i]));
  const links = L.edges.map((e) => [idx.get(e.src_lit_id), idx.get(e.dst_lit_id)]);
  let temp = Math.min(W, H) / 8;
  const steps = 360;
  for (let step = 0; step < steps; step++) {
    P.forEach((p) => { p.dx = 0; p.dy = 0; });
    for (let a = 0; a < n; a++) for (let b = a + 1; b < n; b++) {
      const pa = P[a], pb = P[b];
      let dx = pa.x - pb.x, dy = pa.y - pb.y;
      const d = Math.hypot(dx, dy) || 0.01;
      let f = (k * k) / d;
      const minD = pa.r + pb.r + 34;
      if (d < minD) f += (minD - d) * 4;
      pa.dx += (dx / d) * f; pa.dy += (dy / d) * f;
      pb.dx -= (dx / d) * f; pb.dy -= (dy / d) * f;
    }
    for (const [a, b] of links) {
      const pa = P[a], pb = P[b];
      const dx = pa.x - pb.x, dy = pa.y - pb.y, d = Math.hypot(dx, dy) || 0.01;
      const f = (d * d) / k;
      pa.dx -= (dx / d) * f; pa.dy -= (dy / d) * f;
      pb.dx += (dx / d) * f; pb.dy += (dy / d) * f;
    }
    for (const p of P) {
      p.dx += (W / 2 - p.x) * 0.06 * k / 60; p.dy += (H / 2 - p.y) * 0.09 * k / 60;
      const d = Math.hypot(p.dx, p.dy) || 0.01;
      const move = Math.min(d, temp);
      p.x = Math.max(padX, Math.min(W - padX, p.x + (p.dx / d) * move));
      p.y = Math.max(padTop, Math.min(H - padBottom, p.y + (p.dy / d) * move));
    }
    temp = Math.max(0.5, temp * 0.985);
  }
  return new Map(P.map((p) => [p.id, p]));
}

function renderLitGraph() {
  const box = byId("litgraph");
  const L = litModel();
  renderLitLegend();
  if (!L) return;
  text("litgraph-count", L.ids.length ? `${L.ids.length} papers · ${L.edges.length} links` : "");
  const loose = L.items.filter((l) => !L.deg.has(l.lit_id));
  const lb = byId("litgraph-unlinked");
  lb.hidden = !loose.length || !L.ids.length;
  if (!lb.hidden) {
    lb.replaceChildren(el("span", null, `${loose.length} ${loose.length === 1 ? "paper has" : "papers have"} no links to other papers:`),
      ...loose.slice(0, 20).map((l) => { const b = el("button", "av-idchip", l.lit_id); b.type = "button"; b.title = l.title || ""; b.addEventListener("click", () => openLit(l)); return b; }),
      ...(loose.length > 20 ? [el("span", null, `+${loose.length - 20} more`)] : []));
  }
  if (!L.ids.length) {
    LG.sig = null;
    const msg = el("div", "av-empty");
    msg.append(el("strong", null, "No links between papers yet"), el("span", null, "When a research batch records that one paper extends, cites, contradicts or complements another, it draws here."));
    box.replaceChildren(msg);
    byId("litgraph-panel").replaceChildren();
    return;
  }
  const W = Math.max(box.clientWidth || 0, 320), H = box.clientHeight || 440;
  const sig = `${W}|${L.ids.join(",")}|${L.edges.map((e) => `${e.src_lit_id}>${e.dst_lit_id}:${e.relation}`).join(",")}|${L.ids.map((id) => (L.byId.get(id)?.category || "?")).join(",")}`;
  if (sig !== LG.sig) {
    const pos = litLayout(L, W, H);
    const root = svgEl("svg", { width: W, height: H, role: "img" });
    const defs = svgEl("defs");
    Object.entries(LIT_REL).forEach(([k, s]) => {
      const mk = svgEl("marker", { id: `lg-arrow-${k}`, viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: "auto-start-reverse" });
      mk.append(svgEl("path", { d: "M0,1 L10,5 L0,9 Z", fill: s.color }));
      defs.append(mk);
    });
    root.append(defs);
    const edgeLayer = svgEl("g");
    LG.edges = L.edges.map((e) => {
      const a = pos.get(e.src_lit_id), b = pos.get(e.dst_lit_id);
      const dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy) || 1;
      const s = litRel(e.relation);
      const key = String(e.relation || "").toUpperCase();
      const line = svgEl("line", { class: "lg-edge", x1: a.x + (dx / len) * (a.r + 2), y1: a.y + (dy / len) * (a.r + 2), x2: b.x - (dx / len) * (b.r + 4), y2: b.y - (dy / len) * (b.r + 4),
        stroke: s.color, "stroke-width": s.width, "stroke-dasharray": s.dash, "marker-end": `url(#lg-arrow-${LIT_REL[key] ? key : "CITES"})` });
      edgeLayer.append(line);
      return { line, e };
    });
    root.append(edgeLayer);
    const nodeLayer = svgEl("g");
    LG.nodes = new Map();
    for (const id of L.ids) {
      const p = pos.get(id);
      const item = L.byId.get(id);
      const g = svgEl("g", { class: item ? "lg-node" : "lg-node lg-ghost", transform: `translate(${p.x},${p.y})` });
      if (item) { g.setAttribute("tabindex", "0"); g.setAttribute("role", "button"); }
      g.setAttribute("aria-label", item ? `${id}: ${item.title || ""}` : `${id}, not in the latest papers loaded`);
      const ring = svgEl("circle", { r: p.r + 5, fill: "none", stroke: COL.fg, "stroke-width": 1.6, opacity: 0 });
      const core = item ? svgEl("circle", { class: "lg-core", r: p.r, fill: catColor(item.category), stroke: COL.ink, "stroke-width": 1.5 })
        : svgEl("circle", { class: "lg-core", r: p.r - 1, fill: COL.ink, stroke: COL.faint, "stroke-width": 1.4, "stroke-dasharray": "2 3" });
      const lab = svgEl("text", { y: p.r + 14, "text-anchor": "middle", "font-size": 11, "font-family": "ui-monospace, SF Mono, Cascadia Mono, Menlo, Consolas, monospace" });
      lab.textContent = id;
      g.append(ring, core, lab);
      if (item) {
        g.addEventListener("click", () => selectPaper(id));
        g.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); selectPaper(id); } });
      }
      g.addEventListener("mouseenter", () => litTip(id));
      g.addEventListener("focus", () => litTip(id));
      g.addEventListener("mouseleave", () => { LG.tip.hidden = true; });
      g.addEventListener("blur", () => { LG.tip.hidden = true; });
      nodeLayer.append(g);
      LG.nodes.set(id, { g, ring, lab });
    }
    root.append(nodeLayer);
    LG.tip = el("div", "av-tip"); LG.tip.hidden = true;
    Object.assign(LG, { sig, pos, W, H, root });
    box.replaceChildren(root, LG.tip);
  }
  applyLitGraphSelection();
  renderLitPanel();
}
function litTip(id) {
  const p = LG.pos.get(id);
  const item = model.lits.find((l) => l.lit_id === id);
  if (!p) return;
  const head = el("div", "av-tip-id"); head.append(el("span", null, id), el("span", null, item ? (LIT_CAT[String(item.category).toUpperCase()] || label(item.category)) : "not loaded"));
  LG.tip.replaceChildren(head, el("div", "av-tip-title", item?.title || "Older than the latest papers loaded."));
  LG.tip.hidden = false;
  LG.tip.style.left = `${Math.min(Math.max(6, p.x + p.r + 10), LG.W - 250)}px`;
  LG.tip.style.top = `${Math.max(6, p.y - 30)}px`;
}
function applyLitGraphSelection() {
  if (!LG.sig) return;
  const L = litModel();
  const sel = litSelected(L);
  const near = litNeighbours(L, sel);
  for (const { line, e } of LG.edges) {
    const on = e.src_lit_id === sel || e.dst_lit_id === sel;
    line.style.opacity = on ? 1 : 0.14;
    line.style.strokeWidth = `${litRel(e.relation).width + (on ? 0.6 : 0)}px`;
  }
  for (const [id, n] of LG.nodes) {
    n.g.style.opacity = near.has(id) ? 1 : 0.3;
    n.ring.style.opacity = id === sel ? 1 : 0;
    n.lab.style.fill = id === sel ? COL.fg : near.has(id) ? COL.muted : COL.faint;
    n.lab.style.fontWeight = id === sel ? 600 : 400;
  }
  LG.root.setAttribute("aria-label", `Literature graph: ${L.ids.length} papers, ${L.edges.length} links. Selected ${sel}.`);
}
function renderLitPanel() {
  const box = byId("litgraph-panel");
  const L = litModel();
  if (!L || !L.ids.length) { box.replaceChildren(); return; }
  const id = litSelected(L);
  const item = L.byId.get(id);
  const out = [];
  const top = el("div", "lg-panel-top");
  const cat = el("span", "lg-cat", item ? (LIT_CAT[String(item.category).toUpperCase()] || label(item.category)) : "Not loaded");
  cat.style.color = item ? catColor(item.category) : COL.faint;
  top.append(el("span", "lg-id", id), cat);
  out.push(top);
  if (item) {
    const url = safeExternalUrl(item.external_url);
    let title;
    if (item.has_cached_text || item.source_ref || url) {
      title = el("button", "lg-title", item.title || id); title.type = "button";
      title.title = item.has_cached_text ? "Read cached text" : url ? "Open the source" : "Look up in the HTML cache";
      title.addEventListener("click", () => openLit(item));
    } else title = el("div", "lg-title", item.title || id);
    out.push(title);
    if (item.source_ref) out.push(el("div", "lg-ref", item.source_ref));
  } else out.push(el("div", "av-muted", "This paper is older than the latest papers the server sends."));
  const section = (labelText, list) => {
    const sec = el("div");
    sec.append(el("div", "lg-sec", `${labelText} · ${list.length}`));
    if (!list.length) { sec.append(el("div", "av-muted", labelText === "Links out" ? "This paper links to no other paper." : "No other paper links here.")); return sec; }
    const ul = el("ul", "lg-links");
    list.forEach(({ other, e, dir }) => {
      const s = litRel(e.relation);
      const loaded = L.byId.has(other);
      const li = el("li", `lg-link${loaded ? "" : " is-ghost"}`);
      const head = el("div", "lg-link-head");
      const svg = svgEl("svg", { width: 18, height: 12 });
      svg.append(svgEl("line", { x1: dir === "out" ? 1 : 6, x2: dir === "out" ? 12 : 17, y1: 6, y2: 6, stroke: s.color, "stroke-width": s.width, "stroke-dasharray": s.dash }));
      svg.append(svgEl("path", { d: dir === "out" ? "M11,2.5 L17,6 L11,9.5 Z" : "M7,2.5 L1,6 L7,9.5 Z", fill: s.color }));
      head.append(svg, el("span", null, dir === "out" ? s.out : s.in), el("code", null, other), el("span", "lg-link-title", L.byId.get(other)?.title || "not loaded"));
      li.append(head);
      if (e.rationale) li.append(el("div", "lg-why", e.rationale));
      if (loaded) {
        li.tabIndex = 0;
        li.addEventListener("click", () => selectPaper(other));
        li.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); selectPaper(other); } });
      }
      ul.append(li);
    });
    sec.append(ul);
    return sec;
  };
  out.push(section("Links out", L.edges.filter((e) => e.src_lit_id === id).map((e) => ({ other: e.dst_lit_id, e, dir: "out" }))));
  out.push(section("Links in", L.edges.filter((e) => e.dst_lit_id === id).map((e) => ({ other: e.src_lit_id, e, dir: "in" }))));
  const exps = item?.linked_exp_ids || [];
  const ex = el("div");
  ex.append(el("div", "lg-sec", `Linked experiments · ${exps.length}`));
  const chips = el("div", "lg-chips");
  if (!exps.length) chips.append(el("span", "av-muted", "No experiment references this paper yet."));
  const fid = focusId(model);
  exps.forEach((x) => chips.append(idChip(x, fid)));
  ex.append(chips);
  out.push(ex);
  if (box.dataset.shown && box.dataset.shown !== id && motion) out.forEach((n, i) => { n.classList.add("av-fade"); n.style.animationDelay = `${i * 30}ms`; });
  box.dataset.shown = id;
  box.replaceChildren(...out);
}

/* ---------- literature ---------- */
function updateLitFilter(items) {
  const select = byId("literature-filter");
  const chosen = select.value;
  const cats = [...new Set(items.map((item) => item.category))];
  if (chosen && !cats.includes(chosen)) cats.push(chosen);
  cats.sort();
  const key = cats.join("|");
  if (select.dataset.cats !== key) {
    select.replaceChildren(new Option("All categories", ""), ...cats.map((c) => new Option(label(c), c)));
    select.value = chosen;
    select.dataset.cats = key;
  }
}
function renderLiterature() {
  const m = model;
  const LGM = litModel();
  const litSelId = LGM ? litSelected(LGM) : null;
  const litNear = LGM && litSelId ? litNeighbours(LGM, litSelId) : new Set();
  const items = m.lits;
  updateLitFilter(items);
  const chosen = byId("literature-filter").value;
  const matching = items.filter((item) => !chosen || item.category === chosen);
  const box = byId("literature");
  const fid = focusId(m);
  const fam = family(m, fid);
  const hot = new Set([fid, ...fam.anc, ...fam.sib]);
  if (!matching.length) {
    const msg = el("div", "av-empty");
    const unavailable = m.data.database.health === "unavailable";
    msg.append(el("strong", null, unavailable ? "Literature database unavailable" : chosen ? "No matching reviews" : "No literature reviews recorded"),
      el("span", null, unavailable ? "Retrying on the next refresh." : chosen ? "Choose another category to see more reviews." : "Synthesized baselines and dead ends will appear here."));
    box.replaceChildren(msg);
  } else {
    box.replaceChildren(...matching.map((item) => {
      const ids = item.linked_exp_ids || [];
      const isHot = ids.some((id) => hot.has(id));
      const role = litSelId && item.lit_id === litSelId ? " is-on" : litNear.has(item.lit_id) ? " is-near" : "";
      const card = el("div", `av-lit${isHot ? " is-hot" : ""}${role}${!isHot && !role ? " is-dim" : ""}`);
      card.addEventListener("click", (ev) => { if (!ev.target.closest("button, a")) selectPaper(item.lit_id); });
      card.style.viewTransitionName = vtName("lit", item.lit_id);
      const head = el("div", "av-lit-head");
      const cat = el("span", "av-cat", label(item.category));
      cat.style.color = catColor(item.category);
      head.append(el("span", "av-lit-id", item.lit_id), cat);
      const url = safeExternalUrl(item.external_url);
      let title;
      if (!item.has_cached_text && url) {
        title = el("a", "av-lit-title", `${item.title || item.lit_id} ↗`);
        title.href = url; title.target = "_blank"; title.rel = "noopener noreferrer";
      } else if (item.has_cached_text || item.source_ref) {
        title = el("button", "av-lit-title", item.title || item.lit_id); title.type = "button";
        title.title = item.has_cached_text ? "Read cached text" : "Look up in the HTML cache";
        title.addEventListener("click", () => openLit(item));
      } else title = el("span", "av-lit-title", item.title || item.lit_id);
      const foot = el("div", "av-lit-foot");
      ids.forEach((id) => foot.append(idChip(id, fid)));
      const litEdges = item.linked_lit_edges || [];
      foot.append(el("span", null, [ids.length || litEdges.length ? null : "Unlinked synthesis note", item.has_cached_text && "cached", item.age_sec != null && `${duration(item.age_sec)} ago`].filter(Boolean).join(" · ")));
      card.append(head, title);
      if (item.summary) card.append(el("p", "av-lit-sum", item.summary));
      if (litEdges.length) {
        const line = el("div", "av-lit-links");
        litEdges.forEach((edge, i) => {
          if (i) line.append(" · ");
          const rel = litRel(edge.relation);
          const verb = el("span", edge.rationale ? "why" : null, `${edge.direction === "out" ? rel.out : rel.in} `);
          if (edge.rationale) verb.title = edge.rationale;
          line.append(verb, el("b", null, edge.lit_id));
        });
        card.append(line);
      }
      card.append(foot);
      return card;
    }));
  }
  const total = m.data.literature?.total ?? 0;
  text("literature-count", total > 0 ? (total > items.length || chosen ? `${matching.length} shown · ${int(total)} total` : `${int(total)} total`) : "");
}

/* ---------- literature reader (unchanged from the previous page) ---------- */
function safeExternalUrl(raw) {
  if (typeof raw !== "string" || !raw.trim()) return null;
  try {
    const parsed = new URL(raw.trim());
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

function openExternalTab(url) {
  const safe = safeExternalUrl(url);
  if (safe) window.open(safe, "_blank", "noopener,noreferrer");
}

function showReaderDialog({ title, meta, statusText, bodyText, externalUrl, externalKind }) {
  if (!litDialog) return;
  text("lit-reader-title", title || "Literature");
  text("lit-reader-meta", meta || "");
  const statusNode = byId("lit-reader-status");
  statusNode.hidden = !statusText;
  statusNode.textContent = statusText || "";
  text("lit-reader-body", bodyText || "");
  const sourceLink = byId("lit-reader-source");
  const safeUrl = safeExternalUrl(externalUrl);
  if (safeUrl) {
    sourceLink.href = safeUrl;
    sourceLink.textContent = externalKind === "pdf" ? "Open PDF ↗" : "Open source ↗";
    sourceLink.hidden = false;
  } else {
    sourceLink.removeAttribute("href");
    sourceLink.hidden = true;
  }
  if (!litDialog.open) litDialog.showModal();
}

async function openLiteratureReader(item) {
  if (!item) return;
  const token = ++readerToken;
  showReaderDialog({
    title: item.title || item.lit_id,
    meta: [item.lit_id, label(item.category)].filter(Boolean).join(" · "),
    statusText: "Loading cached text…",
    bodyText: "",
    externalUrl: item.external_url,
    externalKind: item.external_kind,
  });
  try {
    const response = await fetch(`/api/literature/${encodeURIComponent(item.lit_id)}`, { cache: "no-store" });
    if (token !== readerToken) return;
    if (!response.ok) throw new Error("Literature record unavailable");
    const data = await response.json();
    if (token !== readerToken) return;
    if (data.cached && data.text) {
      const meta = [
        data.lit_id,
        label(data.category),
        data.cache_source === "artifact" ? "Local artifact" : "HTML cache",
        data.cached_url || data.source_ref,
        data.text_length ? `${data.text_length.toLocaleString()} chars` : null,
        data.truncated ? "Truncated" : null,
      ].filter(Boolean).join(" · ");
      showReaderDialog({
        title: data.title || data.lit_id,
        meta,
        statusText: "",
        bodyText: data.text,
        externalUrl: data.external_url,
        externalKind: data.external_kind,
      });
      return;
    }
    const safeUrl = safeExternalUrl(data.external_url);
    if (safeUrl) {
      openExternalTab(safeUrl);
      showReaderDialog({
        title: data.title || data.lit_id,
        meta: [data.lit_id, label(data.category), data.source_ref].filter(Boolean).join(" · "),
        statusText: "No cached full text found locally. Opened external source in a new tab (or use the source link above).",
        bodyText: data.summary || "No summary recorded.",
        externalUrl: safeUrl,
        externalKind: data.external_kind,
      });
      return;
    }
    showReaderDialog({
      title: data.title || data.lit_id,
      meta: [data.lit_id, label(data.category), data.source_ref].filter(Boolean).join(" · "),
      statusText: "No cached text or external URL recorded for this literature item.",
      bodyText: data.summary || "No summary recorded.",
      externalUrl: null,
      externalKind: null,
    });
  } catch {
    if (token !== readerToken) return;
    showReaderDialog({
      title: item.title || item.lit_id,
      meta: [item.lit_id, label(item.category)].filter(Boolean).join(" · "),
      statusText: "Could not load cached text from the dashboard server.",
      bodyText: item.summary || "",
      externalUrl: item.external_url,
      externalKind: item.external_kind,
    });
  }
}

async function openCacheLookup(refText, fallbackTitle, fallbackSummary, fallbackUrl, fallbackKind) {
  if (!refText) return;
  const token = ++readerToken;
  showReaderDialog({
    title: fallbackTitle || refText,
    meta: `Cache lookup · ${refText}`,
    statusText: `Looking up "${refText}" in local HTML cache…`,
    bodyText: "",
    externalUrl: fallbackUrl,
    externalKind: fallbackKind,
  });
  try {
    const response = await fetch(`/api/cache/lookup?q=${encodeURIComponent(refText)}`, { cache: "no-store" });
    if (token !== readerToken) return;
    if (!response.ok) throw new Error("Lookup failed");
    const data = await response.json();
    if (token !== readerToken) return;
    if (data.found && data.text) {
      const meta = [
        "HTML cache",
        data.url || refText,
        data.text_length ? `${data.text_length.toLocaleString()} chars` : null,
        data.truncated ? "Truncated" : null,
      ].filter(Boolean).join(" · ");
      showReaderDialog({
        title: data.title || fallbackTitle || refText,
        meta,
        statusText: "",
        bodyText: data.text,
        externalUrl: data.external_url || fallbackUrl,
        externalKind: data.external_kind || fallbackKind,
      });
      return;
    }
    const safeUrl = safeExternalUrl(fallbackUrl);
    if (safeUrl) openExternalTab(safeUrl);
    showReaderDialog({
      title: fallbackTitle || refText,
      meta: `Source · ${refText}`,
      statusText: safeUrl
        ? `Not in local HTML cache for "${refText}". Opened external source in a new tab.`
        : `Not found in local HTML cache for "${refText}".`,
      bodyText: fallbackSummary || "No summary recorded.",
      externalUrl: safeUrl,
      externalKind: fallbackKind,
    });
  } catch {
    if (token !== readerToken) return;
    showReaderDialog({
      title: fallbackTitle || refText,
      meta: `Source · ${refText}`,
      statusText: "Cache lookup failed.",
      bodyText: fallbackSummary || "",
      externalUrl: fallbackUrl,
      externalKind: fallbackKind,
    });
  }
}


/* ---------- refresh loop ---------- */
function renderAll() {
  model = buildModel(latest);
  renderHeadline();
  renderBenchmark();
  renderFlight();
  renderFocusSelect();
  renderLineage();
  renderInspector();
  renderProgress();
  renderRuns();
  renderExperiments();
  renderLiterature();
  renderLitGraph();
}

function schedule() {
  clearTimeout(refreshTimer);
  if (!document.hidden) refreshTimer = setTimeout(refresh, POLL_MS);
}

async function refresh() {
  if (refreshing) return;
  clearTimeout(refreshTimer);
  refreshing = true;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const response = await fetch("/api/telemetry", { signal: controller.signal, cache: "no-store" });
    if (!response.ok) throw new Error("Telemetry snapshot unavailable");
    latest = await response.json();
    disconnected = false;
    renderAll();
  } catch (error) {
    disconnected = true;
    if (latest == null || !(error instanceof TypeError || error.name === "AbortError" || /unavailable/.test(error.message))) console.error(error);
  } finally {
    renderNotice();
    const time = latest ? new Date(latest.observed_at * 1000).toLocaleTimeString() : null;
    const chip = byId("connection");
    chip.replaceChildren();
    if (!disconnected) chip.append(el("span", "av-dot"));
    chip.append(disconnected ? (time ? `Offline · last seen ${time}` : "Disconnected") : `Updated ${time}`);
    chip.dataset.tone = disconnected ? "warn" : "live";
    clearTimeout(timeout);
    refreshing = false;
    schedule();
  }
}

if (litDialog) {
  litDialog.addEventListener("close", () => { litDialog.returnValue = ""; });
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const outsideDialog = (event) => {
      const rect = litDialog.getBoundingClientRect();
      return event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom;
    };
    let pressedOutside = false;
    litDialog.addEventListener("pointerdown", (event) => { pressedOutside = outsideDialog(event); });
    litDialog.addEventListener("pointerup", (event) => {
      if (pressedOutside && outsideDialog(event)) litDialog.close();
      pressedOutside = false;
    });
  }
}

byId("refresh").addEventListener("click", refresh);
byId("focus-best").addEventListener("click", () => setFocus(null));
byId("focus-select").addEventListener("change", (event) => setFocus(event.target.value));
byId("status-filter").addEventListener("change", () => { if (model) withTransition(document.querySelector(".av-tablewrap"), renderExperiments); });
byId("literature-filter").addEventListener("change", () => { if (model) withTransition(byId("literature"), renderLiterature); });
document.addEventListener("visibilitychange", () => { if (document.hidden) clearTimeout(refreshTimer); else refresh(); });
if (typeof ResizeObserver === "function") {
  let widths = "";
  new ResizeObserver(() => {
    const next = `${byId("lineage").clientWidth}|${byId("progress").clientWidth}|${byId("litgraph").clientWidth}`;
    if (model && next !== widths) { widths = next; renderLineage(); renderProgress(); renderLitGraph(); }
  }).observe(document.body);
}
refresh();
