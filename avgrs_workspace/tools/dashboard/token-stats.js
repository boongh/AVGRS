"use strict";

const byId = (id) => document.getElementById(id);
const SVG_NS = "http://www.w3.org/2000/svg";
const PAGE_SIZE = 50;            // matches token_stats.PAGE_SIZE on the server
const AUTO_REFRESH_MS = 15000;   // only while the newest page is shown and the tab is visible

const ROLE_COLORS = { preflight: "#9ba1a9", researcher: "#ad9fdb", worker: "#6fbfae", verifier: "#86a9d8", synthesizer: "#e5bb55" };
const ROLE_ORDER = ["preflight", "researcher", "worker", "verifier", "synthesizer"];
const EXTRA_COLORS = ["#d48fb0", "#d89a6a", "#8fcf8f", "#b9a3d6", "#7fb8cf"];
const SEG = { cached: "rgba(134,169,216,.35)", fresh: "#86a9d8", output: "#e5bb55" };
const HARNESS = { api: "#6fbfae", codex: "#ad9fdb", agy: "#d8a75c", antigravity: "#d8a75c" };

const intFormat = new Intl.NumberFormat();
const pctFormat = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });
const dateTime = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const timeOnly = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const clock = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const dayOnly = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });

let before = null;          // cursor of the page being shown (null = newest)
let cursors = [];           // cursors of the newer pages, for "Newer"
let next = null;            // cursor for "Older"
let activeRequest;
let latest = null;
let refreshTimer;

/* ---------- view transitions for filter changes ---------- */
const MOTION = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: no-preference)").matches : false;
const SUPPORTS_SCOPED_VT = typeof Element !== "undefined" && "startViewTransition" in Element.prototype;
const vtName = (prefix, id) => `${prefix}-${String(id).replace(/[^A-Za-z0-9_-]/g, "_")}`;
/* Scoped view transitions keep the header interactive; browsers with only document-level ones use those
   (this page has no fixed or popover layers they could cover); others update without animation. */
function withTransition(scopeEl, update) {
  if (!MOTION) { update(); return; }
  try {
    if (SUPPORTS_SCOPED_VT && scopeEl) { scopeEl.startViewTransition(update).ready.catch(() => {}); return; }
    if (document.startViewTransition) { document.startViewTransition(update).ready.catch(() => {}); return; }
  } catch { /* fall through */ }
  update();
}
document.querySelectorAll(".tk-card").forEach((card, i) => { card.style.viewTransitionName = `tk-card-${i}`; });
document.querySelectorAll(".tk-kpi").forEach((kpi, i) => { kpi.style.viewTransitionName = `tk-kpi-${i}`; });

/* ---------- small helpers ---------- */
const int = (v) => (v == null ? "—" : intFormat.format(v));
const pct = (v) => (v == null ? "—" : pctFormat.format(v));
function big(v) {
  if (v == null || !Number.isFinite(v)) return "—";
  if (Math.abs(v) >= 1e9) return `${(v / 1e9).toFixed(2)}B`;
  if (Math.abs(v) >= 1e6) return `${(v / 1e6).toFixed(2)}M`;
  if (Math.abs(v) >= 1e4) return `${(v / 1e3).toFixed(1)}K`;
  return intFormat.format(Math.round(v));
}
const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : "—");
const roleName = (role) => cap(role);
function roleColor(role) {
  if (ROLE_COLORS[role]) return ROLE_COLORS[role];
  let h = 0;
  for (const ch of String(role)) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return EXTRA_COLORS[h % EXTRA_COLORS.length];
}
const roleRank = (role) => { const i = ROLE_ORDER.indexOf(role); return i < 0 ? ROLE_ORDER.length : i; };
const byRole = (a, b) => roleRank(a.role) - roleRank(b.role) || String(a.role).localeCompare(String(b.role));

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}
function svg(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) node.setAttribute(k, v);
  return node;
}
function setText(id, value) { const node = byId(id); node.textContent = value; node.classList.remove("tk-loading"); }
function empty(container, message) { container.classList.remove("tk-loading"); container.replaceChildren(el("div", "tk-empty", message)); }

/* Totals of a group of rows shaped like the server's TOTALS columns. */
function totals(rows) {
  const t = { input: 0, output: 0, cached: null, cachedBase: 0, events: 0, incomplete: 0 };
  for (const r of rows) {
    t.input += r.input_tokens || 0;
    t.output += r.output_tokens || 0;
    if (r.cached_tokens != null) {
      t.cached = (t.cached ?? 0) + r.cached_tokens;
      // Older servers do not send cached_base; fall back to all input.
      t.cachedBase += r.cached_base ?? r.input_tokens ?? 0;
    }
    t.events += r.events ?? 1;
    t.incomplete += r.incomplete ?? ((r.input_tokens == null || r.output_tokens == null) ? 1 : 0);
  }
  t.total = t.input + t.output;
  t.hit = t.cached != null && t.cachedBase ? t.cached / t.cachedBase : null;
  t.avg = t.events ? t.total / t.events : null;
  return t;
}
/* Group raw events into TOTALS-shaped rows (fallback for older servers). */
function groupEvents(events, key) {
  const groups = new Map();
  for (const e of events) {
    const k = e[key];
    if (k == null || k === "") continue;
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(e);
  }
  return [...groups.entries()].map(([k, rows]) => {
    const t = totals(rows);
    return { [key]: k, provider: rows[0].provider, harness: rows[0].harness, events: t.events, incomplete: t.incomplete,
      input_tokens: t.input, output_tokens: t.output, cached_tokens: t.cached, cached_base: t.cachedBase };
  });
}
function timelineFromEvents(events) {
  if (!events.length) return null;
  const times = events.map((e) => e.recorded_at);
  const minutes = (Math.max(...times) - Math.min(...times)) / 60;
  const step = 60 * ([2, 5, 10, 15, 30, 60, 120, 240, 480, 1440].find((s) => minutes / s <= 48) || 2880);
  const buckets = new Map();
  for (const e of events) {
    const t = Math.floor(e.recorded_at / step) * step;
    const key = `${t}|${e.role}`;
    if (!buckets.has(key)) buckets.set(key, { t, role: e.role, events: 0, tokens: 0 });
    const b = buckets.get(key);
    b.events += 1;
    b.tokens += (e.input_tokens || 0) + (e.output_tokens || 0);
  }
  return { step_sec: step, buckets: [...buckets.values()], partial: true };
}

/* ---------- headline ---------- */
function renderHeadline(data) {
  const all = totals(data.roles);
  const has = all.events > 0;
  setText("total", has ? big(all.total) : "—");
  setText("input", has ? big(all.input) : "—");
  setText("output", has ? big(all.output) : "—");
  setText("cached-input", big(all.cached));
  setText("hit", pct(all.hit));
  setText("event-count", int(all.events));
  setText("incomplete", int(all.incomplete));
  byId("incomplete").classList.toggle("tk-warn", all.incomplete > 0);
  setText("avg", has ? big(all.avg) : "—");
  byId("total").title = has ? `${int(all.total)} tokens` : "";
  byId("input").title = has ? `${int(all.input)} tokens` : "";
  byId("output").title = has ? `${int(all.output)} tokens` : "";
  const circumference = 2 * Math.PI * 21;
  byId("hit-arc").setAttribute("stroke-dasharray", `${(all.hit || 0) * circumference} ${circumference}`);
  byId("hit-arc").style.opacity = all.hit ? 1 : 0;

  const take = byId("takeaway");
  if (!has) { take.replaceChildren("No usage recorded for this selection."); return all; }
  const top = [...data.roles].sort((a, b) => (b.input_tokens + b.output_tokens) - (a.input_tokens + a.output_tokens))[0];
  const roleB = el("b", null, `${roleName(top.role)}s`);
  roleB.style.color = roleColor(top.role);
  take.replaceChildren(
    el("b", null, big(all.total)), " tokens across ", el("b", null, int(all.events)), " calls. ",
    roleB, " used ", el("b", null, pct((top.input_tokens + top.output_tokens) / (all.total || 1))), " of them",
    ...(all.hit == null ? ["."] : [", and ", el("b", null, pct(all.hit)), " of input was served from cache."]),
  );
  return all;
}

/* ---------- tokens over time ---------- */
function niceStep(raw) {
  const exp = Math.pow(10, Math.floor(Math.log10(raw || 1)));
  const f = raw / exp;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * exp;
}
function renderTimeline(data) {
  const box = byId("timeline");
  const tl = data.timeline || timelineFromEvents(data.events);
  box.classList.remove("tk-loading");
  byId("timeline-sub").textContent = tl
    ? `Input + output per ${tl.step_sec >= 3600 ? `${tl.step_sec / 3600} h` : `${tl.step_sec / 60} min`}, stacked by role.${tl.partial ? " Showing this page of events only." : ""} Point at a bar for the breakdown.`
    : "Input + output per time slice, stacked by role.";
  if (!tl || !tl.buckets.length) { empty(box, "No usage recorded for this selection."); return; }

  const step = tl.step_sec;
  const slices = new Map();
  for (const b of tl.buckets) {
    if (!slices.has(b.t)) slices.set(b.t, { t: b.t, roles: [], total: 0, events: 0 });
    const s = slices.get(b.t);
    s.roles.push(b); s.total += b.tokens; s.events += b.events;
  }
  const data2 = [...slices.values()].sort((a, b) => a.t - b.t);
  data2.forEach((s) => s.roles.sort(byRole));
  const roles = [...new Set(tl.buckets.map((b) => b.role))].sort((a, b) => roleRank(a) - roleRank(b) || a.localeCompare(b));
  byId("role-legend").replaceChildren(...roles.map((r) => {
    const s = el("span"); const i = el("i", "tk-sw"); i.style.background = roleColor(r); s.append(i, roleName(r)); return s;
  }));

  const W = Math.max(box.clientWidth || 0, 300), H = 260;
  const m = { t: 12, r: 12, b: 28, l: 56 };
  const t0 = data2[0].t, t1 = data2[data2.length - 1].t + step;
  const x = (t) => m.l + ((t - t0) / (t1 - t0 || 1)) * (W - m.l - m.r);
  const maxTotal = Math.max(...data2.map((d) => d.total), 1);
  const yStep = niceStep(maxTotal / 4);
  const yMax = Math.ceil(maxTotal / yStep) * yStep;
  const y = (v) => H - m.b - (v / yMax) * (H - m.b - m.t);
  const bw = Math.max(2, x(t0 + step) - x(t0) - 2);

  const root = svg("svg", { width: W, height: H, role: "img", "aria-label": `Tokens per time slice, stacked by role, ${data2.length} slices.` });
  for (let v = 0; v <= yMax + 1e-9; v += yStep) {
    root.append(svg("line", { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v), stroke: v === 0 ? "#2c323b" : "rgba(255,255,255,.045)" }));
    const label = svg("text", { x: m.l - 8, y: y(v) + 4, "text-anchor": "end", class: "tk-axis" });
    label.textContent = big(v);
    root.append(label);
  }
  const longSpan = (t1 - t0) > 86400;
  const ticks = Math.max(2, Math.floor((W - m.l - m.r) / 110));
  for (let i = 0; i <= ticks; i++) {
    const t = t0 + ((t1 - t0) * i) / ticks;
    const label = svg("text", { x: Math.min(Math.max(x(t), m.l + 20), W - m.r - 20), y: H - 8, "text-anchor": "middle", class: "tk-axis" });
    label.textContent = (longSpan ? dateTime : timeOnly).format(t * 1000);
    root.append(label);
  }
  const bars = svg("g");
  const segsBySlice = new Map();
  for (const s of data2) {
    let acc = 0;
    const segs = [];
    for (const r of s.roles) {
      if (!r.tokens) continue;
      const seg = svg("rect", { class: "tk-seg", x: x(s.t) + 1, width: bw, y: y(acc + r.tokens), height: Math.max(0.5, y(acc) - y(acc + r.tokens)), fill: roleColor(r.role), rx: 1.5 });
      bars.append(seg); segs.push(seg);
      acc += r.tokens;
    }
    segsBySlice.set(s.t, segs);
  }
  root.append(bars);

  const tip = el("div", "tk-tip"); tip.hidden = true;
  const hover = svg("g");
  for (const s of data2) {
    const hit = svg("rect", { x: x(s.t), width: bw + 2, y: m.t, height: H - m.b - m.t, fill: "transparent" });
    hit.addEventListener("mouseenter", () => {
      for (const [t, segs] of segsBySlice) segs.forEach((seg) => { seg.style.opacity = t === s.t ? 1 : 0.35; });
      const rows = s.roles.map((r) => [roleColor(r.role), roleName(r.role), int(r.tokens)]).concat([[null, "Total", int(s.total)]]);
      tip.replaceChildren(el("div", "tk-tip-h", `${dateTime.format(s.t * 1000)} · ${s.events} calls`), ...rows.map(([c, k, v]) => {
        const row = el("div", "tk-tip-r"); const left = el("span");
        if (c) { const i = el("i"); i.style.background = c; left.append(i); }
        left.append(k); row.append(left, el("span", null, v)); return row;
      }));
      tip.hidden = false;
      tip.style.left = `${Math.min(Math.max(4, x(s.t) + 14), W - 210)}px`;
      tip.style.top = `${m.t}px`;
    });
    hit.addEventListener("mouseleave", () => {
      bars.querySelectorAll("rect").forEach((seg) => { seg.style.opacity = 1; });
      tip.hidden = true;
    });
    hover.append(hit);
  }
  root.append(hover);
  box.replaceChildren(root, tip);
}

/* ---------- by role ---------- */
function renderRoles(data, all) {
  const box = byId("roles");
  if (!data.roles.length || !all.events) { empty(box, "No role totals for this selection."); return; }
  const rows = [...data.roles].sort(byRole);
  const max = Math.max(...rows.map((r) => r.input_tokens + r.output_tokens), 1);
  box.classList.remove("tk-loading");
  box.replaceChildren(...rows.map((r) => {
    const t = totals([r]);
    const item = el("div");
    item.style.viewTransitionName = vtName("role", r.role);
    const top = el("div", "tk-role-top");
    const name = el("span", "tk-role-name"); const dot = el("i"); dot.style.background = roleColor(r.role);
    name.append(dot, roleName(r.role));
    const val = el("span", "tk-role-val", big(t.total)); val.title = `${int(t.total)} tokens`;
    val.append(el("small", null, pct(t.total / (all.total || 1))));
    top.append(name, val);
    const stack = el("div", "tk-stack");
    const cached = r.cached_tokens || 0;
    [["cached", cached], ["fresh", Math.max(0, r.input_tokens - cached)], ["output", r.output_tokens]].forEach(([k, v]) => {
      const seg = el("i"); seg.style.width = `${(v / max) * 100}%`; seg.style.background = SEG[k];
      seg.title = `${k === "fresh" ? "Fresh input" : cap(k)}: ${int(v)}`; stack.append(seg);
    });
    const meta = el("div", "tk-role-meta");
    meta.append(el("span", null, `${int(t.events)} calls`), el("span", null, `${big(t.avg)}/call`),
      el("span", null, t.hit == null ? "cache n/a" : `${pct(t.hit)} cached`));
    if (t.incomplete) meta.append(el("span", "tk-warn", `${int(t.incomplete)} incomplete`));
    item.append(top, stack, meta);
    return item;
  }));
}

/* ---------- ranked bar lists ---------- */
function barList(box, items, { emptyText, name, small, color, isOn, onClick }) {
  if (!items.length) { empty(box, emptyText); return; }
  box.classList.remove("tk-loading");
  const scrollTop = box.scrollTop;
  const max = Math.max(...items.map((d) => d.total), 1);
  box.replaceChildren(...items.map((d) => {
    const row = el("div", `tk-bar${onClick ? " is-click" : ""}${isOn && isOn(d) ? " is-on" : ""}`);
    row.style.viewTransitionName = vtName(box.id, name(d));
    const label = el("span", "tk-bar-name", name(d));
    if (small) label.append(el("small", null, small(d)));
    label.title = name(d);
    const value = el("span", "tk-bar-val", d.total == null ? "—" : big(d.total));
    if (d.total != null) value.title = `${int(d.total)} tokens`;
    const track = el("span", "tk-bar-track"); const fill = el("i");
    fill.style.width = d.total ? `${Math.max(2, (d.total / max) * 100)}%` : "0";
    fill.style.background = color(d); track.append(fill);
    row.append(label, value, track);
    if (onClick) {
      row.tabIndex = 0;
      row.setAttribute("role", "button");
      if (isOn) row.setAttribute("aria-pressed", String(isOn(d)));
      row.addEventListener("click", () => onClick(d));
      row.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); onClick(d); } });
    }
    return row;
  }));
  box.scrollTop = scrollTop;
}
const withTotal = (r) => Object.assign({}, r, { total: (r.input_tokens ?? 0) + (r.output_tokens ?? 0) });

function renderModels(data) {
  const fromServer = Array.isArray(data.models) && (data.models.length || !data.events.length);
  const rows = (fromServer ? data.models : groupEvents(data.events, "model")).map(withTotal).sort((a, b) => b.total - a.total);
  barList(byId("models"), rows, {
    emptyText: "No models for this selection.",
    name: (d) => d.model,
    small: (d) => `${d.provider} · ${int(d.events)} calls${fromServer ? "" : " (this page)"}`,
    color: (d) => HARNESS[String(d.harness).toLowerCase()] || "#60a5fa",
  });
}
function renderExperiments(data) {
  const fromServer = Array.isArray(data.experiments) && (data.experiments.length || !data.events.length);
  const rows = (fromServer ? data.experiments : groupEvents(data.events, "experiment")).map(withTotal).sort((a, b) => b.total - a.total).slice(0, 10);
  barList(byId("experiments"), rows, {
    emptyText: "No calls tied to an experiment here.",
    name: (d) => d.experiment,
    small: (d) => `${int(d.events)} calls · ${big(d.events ? d.total / d.events : null)}/call`,
    color: () => "#2dd4bf",
  });
}
function renderBatches(data, batch) {
  const hasTotals = data.batches.some((b) => b.events != null);
  const rows = data.batches.map((b) => Object.assign({}, b, { total: hasTotals ? (b.input_tokens ?? 0) + (b.output_tokens ?? 0) : null }));
  barList(byId("batches"), rows, {
    emptyText: "No batches recorded.",
    name: (d) => d.batch_id,
    small: (d) => [d.harness, dateTime.format(d.latest * 1000), d.events != null && `${int(d.events)} calls`].filter(Boolean).join(" · "),
    color: (d) => HARNESS[String(d.harness).toLowerCase()] || "#60a5fa",
    isOn: (d) => d.batch_id === batch,
    onClick: (d) => chooseBatch(batch === d.batch_id ? "" : d.batch_id),
  });
  byId("clear-batch").disabled = !batch;
}

/* ---------- events table ---------- */
function cell(primary, secondary, className) {
  const td = el("td", className, primary);
  if (secondary) td.append(el("small", null, secondary));
  return td;
}
function renderShadowDecisions(data) {
  const rows = data.shadow_decisions || [];
  const labels = { ready: "Ready", blocker_visible: "Blocker visible", insufficient_evidence: "Insufficient evidence" };
  const pct = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });
  byId("shadow-card").hidden = !rows.length;
  byId("shadow-decisions").replaceChildren(...rows.map((decision) => {
    const tr = el("tr");
    const revision = [decision.iteration && `Review ${decision.iteration}`, decision.commit_hash?.slice(0, 10)].filter(Boolean).join(" · ");
    const probabilities = Object.entries(decision.probabilities || {})
      .map(([name, value]) => `${labels[name]} ${pct.format(value)}`).join(" · ");
    const outcome = decision.status === "ok"
      ? labels[decision.choice] || "—"
      : [decision.status?.replaceAll("_", " "), decision.http_status].filter(Boolean).join(" ");
    tr.append(
      cell(clock.format(decision.recorded_at * 1000), dayOnly.format(decision.recorded_at * 1000), "mono"),
      cell(decision.exp_id || "—", revision, "mono"),
      cell(decision.model || decision.requested_model || "—", decision.provider),
      cell(outcome || "—", probabilities),
      cell(decision.verifier_status || "—"),
    );
    return tr;
  }));
}
function renderEvents(data, all) {
  const body = byId("events");
  if (!data.events.length) {
    const td = cell("No usage events to show.", null, "tk-empty"); td.colSpan = 9;
    const tr = el("tr"); tr.append(td); body.replaceChildren(tr);
  } else {
    const maxTokens = Math.max(...data.events.map((e) => (e.input_tokens || 0) + (e.output_tokens || 0)), 1);
    body.replaceChildren(...data.events.map((e) => {
      const tr = el("tr");
      tr.style.viewTransitionName = vtName("ev", e.id ?? `${e.recorded_at}-${e.role}`);
      const when = cell(clock.format(e.recorded_at * 1000), dayOnly.format(e.recorded_at * 1000), "mono");
      when.title = new Date(e.recorded_at * 1000).toLocaleString();
      const role = el("td"); const rc = el("span", "tk-rolecell"); const dot = el("i"); dot.style.background = roleColor(e.role);
      rc.append(dot, roleName(e.role)); role.append(rc);
      if (e.assignment) role.append(el("small", null, e.assignment));
      const batchCell = cell(e.batch_id.slice(0, 24), e.workflow_id === e.batch_id ? "" : `Workflow ${e.workflow_id.slice(0, 24)}`, "mono");
      batchCell.title = e.workflow_id === e.batch_id ? e.batch_id : `${e.batch_id} / ${e.workflow_id}`;
      const input = cell(int(e.input_tokens), null, "num");
      const mini = el("span", "tk-mini");
      const cached = e.cached_tokens || 0;
      [["cached", cached], ["fresh", Math.max(0, (e.input_tokens || 0) - cached)], ["output", e.output_tokens || 0]].forEach(([k, v]) => {
        const seg = el("i"); seg.style.width = `${(v / maxTokens) * 100}%`; seg.style.background = SEG[k]; mini.append(seg);
      });
      input.prepend(mini);
      if (e.input_tokens == null) input.classList.add("tk-warn");
      const output = cell(int(e.output_tokens), null, "num");
      if (e.output_tokens == null) output.classList.add("tk-warn");
      tr.append(when, role, batchCell, cell(e.experiment || "—", null, "mono"),
        cell(e.model, `${e.provider} · ${e.harness}`), cell(e.reasoning_effort ?? "—"),
        input, output, cell(int(e.cached_tokens), null, "num"));
      return tr;
    }));
  }
  byId("event-list").scrollTop = 0;
  const offset = cursors.length * PAGE_SIZE;
  byId("page-info").textContent = data.events.length
    ? `${int(offset + 1)}–${int(offset + data.events.length)} of ${int(all.events)}`
    : "";
  next = data.next;
  byId("older").disabled = next === null;
  byId("newer").disabled = before === null;
  byId("newest").disabled = before === null;
}

/* ---------- page ---------- */
function render(data, batch) {
  latest = { data, batch };
  const choices = data.batches.map(({ batch_id, latest: when }) => new Option(`${batch_id.slice(0, 24)} · ${dateTime.format(when * 1000)}`, batch_id));
  byId("batch").replaceChildren(new Option("All batches", ""), ...choices);
  byId("batch").value = batch;
  byId("sample").hidden = data.source !== "sample" || !data.batches.length;

  const all = renderHeadline(data);
  const status = byId("status");
  status.hidden = !all.incomplete;
  status.dataset.tone = "";
  status.textContent = all.incomplete ? `${int(all.incomplete)} events have incomplete token counts. Totals include reported counts only.` : "";

  renderTimeline(data);
  renderRoles(data, all);
  renderModels(data);
  renderExperiments(data);
  renderBatches(data, batch);
  renderShadowDecisions(data);
  renderEvents(data, all);

  const chip = byId("connection");
  chip.dataset.tone = data.source === "sample" ? "sample" : "live";
  chip.textContent = `${data.source === "sample" ? "Synthetic preview" : "Live records"} · ${timeOnly.format(Date.now())}`;
}

function schedule() {
  clearTimeout(refreshTimer);
  if (!document.hidden && before === null) refreshTimer = setTimeout(refresh, AUTO_REFRESH_MS);
}

async function refresh(animate = false) {
  clearTimeout(refreshTimer);
  activeRequest?.abort();
  const request = new AbortController();
  activeRequest = request;
  const batch = byId("batch").value;
  const params = new URLSearchParams({ source: byId("source").value, batch });
  if (before !== null) params.set("before", before);
  try {
    const response = await fetch(`/api/token-stats?${params}`, { signal: request.signal, cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (request.signal.aborted) return;
    if (animate === true) withTransition(document.querySelector("main"), () => render(data, batch));
    else render(data, batch);
  } catch {
    if (request.signal.aborted) return;
    const status = byId("status");
    status.hidden = false;
    status.dataset.tone = "error";
    status.textContent = latest ? "Token stats could not be refreshed. Showing the last result." : "Token stats could not be loaded. Retrying automatically.";
    const chip = byId("connection");
    chip.dataset.tone = "error";
    chip.textContent = "Offline";
  } finally {
    if (activeRequest === request) schedule();
  }
}

function resetPaging() { before = null; cursors = []; }
function chooseBatch(batchId) {
  byId("batch").value = batchId;
  if (byId("batch").value !== batchId) {
    byId("batch").append(new Option(batchId, batchId));
    byId("batch").value = batchId;
  }
  resetPaging();
  refresh(true);
}

byId("source").addEventListener("change", () => { byId("batch").value = ""; resetPaging(); refresh(true); });
byId("batch").addEventListener("change", () => { resetPaging(); refresh(true); });
byId("clear-batch").addEventListener("click", () => chooseBatch(""));
byId("refresh").addEventListener("click", () => refresh());
byId("newest").addEventListener("click", () => { resetPaging(); refresh(true); });
byId("newer").addEventListener("click", () => { before = cursors.pop() ?? null; refresh(true); });
byId("older").addEventListener("click", () => { if (next === null) return; cursors.push(before); before = next; refresh(true); });
document.addEventListener("visibilitychange", () => { if (document.hidden) clearTimeout(refreshTimer); else if (before === null) refresh(); });
if (typeof ResizeObserver === "function") {
  let lastWidth = 0;
  new ResizeObserver(([entry]) => {
    const width = Math.round(entry.contentRect.width);
    if (latest && width !== lastWidth) { lastWidth = width; renderTimeline(latest.data); }
  }).observe(byId("timeline"));
}
refresh();
