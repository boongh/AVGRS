"use strict";

const byId = (id) => document.getElementById(id);
const runCards = new Map();
const litCards = new Map();
const litDialog = byId("lit-reader");
let latest;
let refreshTimer;
let refreshing = false;
let disconnected = false;
let readerToken = 0;

function text(id, value) {
  const node = byId(id);
  if (node.textContent !== value) node.textContent = value;
}

function element(tag, value, className) {
  const node = document.createElement(tag);
  if (value != null) node.textContent = value;
  if (className) node.className = className;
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

const names = {
  api: "API",
  impl_ready: "Ready for review", impl_failed: "Implementation failed",
  verifier_pending: "Awaiting verifier", worker_pending: "Awaiting worker",
  synthesis_pending: "Awaiting synthesis", synthesis_pending_save: "Saving synthesis",
  explore_ucb: "UCB exploration", diversity_or_prior_art: "Diversity or prior art",
  known_baseline: "Known baseline", known_dead_end: "Known dead end",
  related_prior_art: "Related prior art",
};

function label(value) {
  if (!value) return "—";
  const key = value.toLowerCase();
  if (Object.hasOwn(names, key)) return names[key];
  const words = key.replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function status(value) {
  const badge = element("span", label(value), "status");
  const state = (value || "").toLowerCase();
  if (state.includes("failed") || state === "interrupted" || state === "known_dead_end") badge.dataset.tone = "error";
  else if (state.includes("deferred") || state === "stale" || state === "aborted") badge.dataset.tone = "warn";
  else if (["active", "running", "researching", "implementing", "verifying", "synthesizing", "known_baseline"].includes(state)) badge.dataset.tone = "live";
  else badge.dataset.tone = "quiet";
  return badge;
}

function renderBenchmark({ database, daemon, queue, experiments }) {
  const daemonLabel = { live: "Online", stale: "Stale", missing: "No heartbeat", invalid: "Invalid heartbeat", unreadable: "Unreadable" };
  text("daemon", daemonLabel[daemon.health] || "Unknown");
  byId("daemon").dataset.tone = daemon.health === "live" ? "live" : daemon.health === "missing" ? "quiet" : "warn";
  text("daemon-age", daemon.age_sec == null ? "" : `Heartbeat ${duration(daemon.age_sec)} ago`);

  const job = queue.running?.[0];
  let current = "None recorded";
  let detail = "";
  if (queue.running_count > 1) {
    current = `${queue.running_count} recorded`;
    detail = queue.running.map((item) => item.exp_id).slice(0, 3).join(", ");
  } else if (job) {
    current = job.exp_id;
    const title = experiments.find((item) => item.exp_id === job.exp_id)?.title;
    detail = [title, job.age_sec != null && `Updated ${duration(job.age_sec)} ago`].filter(Boolean).join(" · ");
  } else if (database.health === "unavailable" || queue.health === "inconsistent") {
    current = "Unconfirmed";
  } else if (daemon.health === "live" && queue.health === "ready" && database.health !== "missing") {
    current = queue.waiting ? "Awaiting pickup" : "Idle";
  }
  text("running", current);
  text("running-age", detail);
  const unknownQueue = queue.waiting == null || (database.health === "missing" && queue.health === "inconsistent");
  text("backlog", unknownQueue ? "Unknown" : String(queue.waiting));
  text("wait", queue.oldest_wait_sec != null ? `Oldest wait ${duration(queue.oldest_wait_sec)}`
    : queue.waiting ? "Wait time unavailable" : "");
}

function makeRunCard(run) {
  const details = element("details", null, "run");
  details.open = run.state === "active";
  const summary = element("summary");
  const name = element("span", null, "run-name");
  const harness = element("strong");
  const id = element("span", run.run_id.slice(0, 8), "run-id");
  id.title = run.run_id;
  const meta = element("span", null, "phase");
  name.append(harness, id, meta);
  const state = element("span");
  summary.append(name, state);
  const list = element("ul", null, "branches");
  const note = element("p", null, "limit-note");
  details.append(summary, list, note);
  return { details, harness, meta, state, list, note };
}

function updateRunCard(card, run, byExperiment) {
  card.harness.textContent = label(run.harness);
  card.meta.textContent = [
    run.mode && label(run.mode), run.phase,
    `${run.branch_count} ${run.branch_count === 1 ? "branch" : "branches"}`,
    `${duration(run.age_sec)} ago`,
  ].filter(Boolean).join(" · ");
  card.state.replaceChildren(status(run.state));
  const observed = ["stale", "failed", "interrupted"].includes(run.state);
  const branches = run.branches.map((branch) => {
    const line = element("li");
    const experiment = byExperiment.get(branch.exp_id);
    const copy = element("span", experiment?.title || branch.exp_id || `Branch ${branch.slot ?? "—"}`, "branch-copy");
    const subtitle = [experiment?.title && branch.exp_id, branch.strategy && label(branch.strategy),
      experiment && label(experiment.status)].filter(Boolean).join(" · ");
    if (subtitle) copy.append(element("small", subtitle));
    const stage = status(branch.stage);
    if (observed) {
      stage.textContent = `Last seen · ${label(branch.stage)}`;
      stage.dataset.tone = "quiet";
    }
    line.append(copy, stage);
    return line;
  });
  card.list.replaceChildren(...branches);
  card.note.hidden = run.branch_count > 0 && run.branch_count === branches.length;
  card.note.textContent = run.branch_count === 0 ? "No branches recorded."
    : `Showing ${branches.length} of ${run.branch_count} branches`;
}

function renderRuns({ workflows, experiments }) {
  const container = byId("swarms");
  const current = new Set(workflows.runs.map((run) => run.run_id));
  for (const [id, card] of runCards) {
    if (!current.has(id)) {
      card.details.remove();
      runCards.delete(id);
    }
  }
  const byExperiment = new Map(experiments.map((item) => [item.exp_id, item]));
  workflows.runs.forEach((run, index) => {
    if (!runCards.has(run.run_id)) runCards.set(run.run_id, makeRunCard(run));
    const card = runCards.get(run.run_id);
    updateRunCard(card, run, byExperiment);
    if (container.children[index] !== card.details) container.insertBefore(card.details, container.children[index] || null);
  });
  const count = workflows.runs.length;
  text("swarm-count", count ? `${count} recent ${count === 1 ? "run" : "runs"}` : "");
  byId("swarm-empty").hidden = count > 0;
  const unavailable = ["unavailable", "partial"].includes(workflows.health);
  text("swarm-empty-title", unavailable ? "Workflow state unavailable" : "No swarms recorded");
  text("swarm-empty-detail", unavailable ? "Retrying on the next refresh." : "Start a research batch to see its branches here.");
}

function updateFilter(experiments) {
  const select = byId("status-filter");
  const chosen = select.value;
  const states = [...new Set(experiments.map((row) => row.status))];
  if (chosen && !states.includes(chosen)) states.push(chosen);
  states.sort();
  const key = states.join("|");
  if (select.dataset.states !== key) {
    select.replaceChildren(new Option("All statuses", ""), ...states.map((s) => new Option(label(s), s)));
    select.value = chosen;
    select.dataset.states = key;
  }
}

function renderExperiments({ database, experiments }) {
  updateFilter(experiments);
  const chosen = byId("status-filter").value;
  byId("filter-wrap").hidden = !chosen && !experiments.length;
  const matching = experiments.filter((row) => !chosen || row.status === chosen);
  const rows = matching.map((experiment) => {
    const row = element("tr");
    const name = element("td", experiment.title || experiment.exp_id);
    if (experiment.title) name.append(element("small", experiment.exp_id));
    const state = element("td");
    state.append(status(experiment.status));
    const mode = experiment.benchmark_mode;
    const kind = element("td", mode === "unknown" ? "Unverified" : label(mode));
    if (experiment.tier_reached > 0 && mode !== "synthetic") kind.append(element("small", `Tier ${experiment.tier_reached}`));
    const score = mode !== "synthetic" && experiment.primary_score != null ? experiment.primary_score.toFixed(4) : "—";
    row.append(name, state, element("td", experiment.worker_attempts ?? "—"), kind,
      element("td", score, "numeric"), element("td", experiment.age_sec == null ? "—" : `${duration(experiment.age_sec)} ago`, "numeric"));
    return row;
  });
  byId("experiments").replaceChildren(...rows);
  byId("experiment-panel").hidden = !rows.length;
  byId("exp-empty").hidden = Boolean(rows.length);
  const unavailable = database.health === "unavailable";
  text("exp-empty-title", unavailable ? "Experiment database unavailable" : chosen ? "No matching experiments" : "No experiments recorded");
  text("exp-empty-detail", unavailable ? "Retrying on the next refresh." : chosen ? "Choose another status to see more results." : "Registered experiments will appear here.");
  const total = database.experiment_count;
  const clipped = total > experiments.length;
  let count = total > 0 ? `${total} total` : "";
  if (clipped || chosen) count = `${matching.length} shown · ${total ?? "—"} total${clipped ? ` · latest ${experiments.length} loaded, active first` : ""}`;
  text("experiment-count", count);
}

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

function makeLitCard(item, openByDefault) {
  const details = element("details", null, "run lit-card");
  details.open = openByDefault;
  const summary = element("summary");
  const name = element("span", null, "run-name");
  const titleSlot = element("span", null, "lit-title-slot");
  const id = element("span", item.lit_id, "run-id");
  const meta = element("span", null, "phase");
  const teaser = element("span", null, "phase lit-teaser");
  name.append(titleSlot, id, meta, teaser);
  const badgeWrap = element("span", null, "lit-actions");
  summary.append(name, badgeWrap);

  const body = element("div", null, "lit-body");
  const fullSummary = element("p", null, "lit-summary");
  const footer = element("div", null, "lit-meta");
  body.append(fullSummary, footer);
  details.append(summary, body);
  return { details, titleSlot, id, meta, teaser, badgeWrap, fullSummary, footer, item: null, headerKey: null, footerKey: null };
}

function buildActionControl(kind, labelText, className, item, onClickFn) {
  const safeUrl = safeExternalUrl(item.external_url);
  if (kind === "ext" && safeUrl) {
    const link = element("a", labelText, className);
    link.href = safeUrl;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.addEventListener("click", (event) => event.stopPropagation());
    return link;
  }
  const btn = element("button", labelText, className);
  btn.type = "button";
  btn.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    onClickFn();
  });
  return btn;
}

function updateLitCard(card, item) {
  card.item = item;
  const extUrl = safeExternalUrl(item.external_url);
  const titleText = item.title || item.lit_id;
  const headerKey = [
    titleText,
    item.category,
    Boolean(item.has_cached_text),
    extUrl || "",
    item.external_kind || "",
    item.source_ref || "",
  ].join("\0");

  if (card.headerKey !== headerKey) {
    card.headerKey = headerKey;
    let titleNode;
    let pillNode = null;
    if (item.has_cached_text) {
      titleNode = buildActionControl("cached", titleText, "lit-title-btn", item, () => openLiteratureReader(card.item));
      pillNode = buildActionControl("cached", "Cached text", "lit-open-pill lit-open-cached", item, () => openLiteratureReader(card.item));
    } else if (extUrl) {
      titleNode = buildActionControl("ext", titleText, "lit-title-link", item);
      pillNode = buildActionControl("ext", item.external_kind === "pdf" ? "PDF ↗" : "Source ↗", "lit-open-pill lit-open-ext", item);
    } else if (item.source_ref) {
      titleNode = buildActionControl(
        "lookup",
        titleText,
        "lit-title-btn",
        item,
        () => openCacheLookup(card.item.source_ref, card.item.title, card.item.summary, card.item.external_url, card.item.external_kind),
      );
      pillNode = buildActionControl(
        "lookup",
        "Lookup cache",
        "lit-open-pill lit-open-ext",
        item,
        () => openCacheLookup(card.item.source_ref, card.item.title, card.item.summary, card.item.external_url, card.item.external_kind),
      );
    } else {
      titleNode = element("strong", titleText);
    }
    card.titleSlot.replaceChildren(titleNode);
    const badges = pillNode ? [pillNode, status(item.category)] : [status(item.category)];
    card.badgeWrap.replaceChildren(...badges);
  }

  const linkedTxt = item.linked_exp_ids?.length
    ? `Linked: ${item.linked_exp_ids.join(", ")}`
    : "Unlinked synthesis note";
  card.meta.textContent = [
    linkedTxt,
    item.age_sec != null && `${duration(item.age_sec)} ago`,
  ].filter(Boolean).join(" · ");
  card.teaser.textContent = item.summary || "";
  card.fullSummary.textContent = item.summary || "No summary recorded.";

  const footerKey = [
    (item.linked_exp_ids || []).join(","),
    item.source_ref || "",
    Boolean(item.has_cached_text),
    extUrl || "",
  ].join("\0");
  if (card.footerKey !== footerKey) {
    card.footerKey = footerKey;
    const metaNodes = [];
    if (item.linked_exp_ids?.length) {
      metaNodes.push(document.createTextNode("Experiments: "));
      item.linked_exp_ids.forEach((eid) => metaNodes.push(element("span", eid, "lit-exp-pill")));
    }
    if (item.source_ref) {
      metaNodes.push(document.createTextNode("Source: "));
      if (item.has_cached_text) {
        metaNodes.push(buildActionControl("cached", item.source_ref, "lit-ref-action", item, () => openLiteratureReader(card.item)));
      } else if (extUrl) {
        metaNodes.push(buildActionControl("ext", `${item.source_ref} ↗`, "lit-ref-action", item));
      } else {
        metaNodes.push(buildActionControl(
          "lookup",
          item.source_ref,
          "lit-ref-action",
          item,
          () => openCacheLookup(card.item.source_ref, card.item.title, card.item.summary, card.item.external_url, card.item.external_kind),
        ));
      }
    }
    card.footer.hidden = metaNodes.length === 0;
    card.footer.replaceChildren(...metaNodes);
  }
}

function renderLiterature({ database, literature }) {
  const items = literature?.items || [];
  updateLitFilter(items);
  const chosen = byId("literature-filter").value;
  byId("lit-filter-wrap").hidden = !chosen && !items.length;
  const matching = items.filter((item) => !chosen || item.category === chosen);

  const container = byId("literature");
  const current = new Set(matching.map((item) => item.lit_id));
  for (const [id, card] of litCards) {
    if (!current.has(id)) {
      card.details.remove();
      litCards.delete(id);
    }
  }
  matching.forEach((item, index) => {
    if (!litCards.has(item.lit_id)) litCards.set(item.lit_id, makeLitCard(item, index === 0));
    const card = litCards.get(item.lit_id);
    updateLitCard(card, item);
    if (container.children[index] !== card.details) container.insertBefore(card.details, container.children[index] || null);
  });

  const empty = !matching.length;
  byId("literature").hidden = empty;
  byId("lit-empty").hidden = !empty;
  const unavailable = database.health === "unavailable";
  text("lit-empty-title", unavailable ? "Literature database unavailable" : chosen ? "No matching reviews" : "No literature reviews recorded");
  text("lit-empty-detail", unavailable ? "Retrying on the next refresh." : chosen ? "Choose another category to see more reviews." : "Synthesized baselines and dead ends will appear here.");

  const total = literature?.total ?? 0;
  const clipped = total > items.length;
  let count = total > 0 ? `${total} total` : "";
  if (clipped || chosen) count = `${matching.length} shown · ${total} total`;
  text("literature-count", count);
}

function renderNotice(data) {
  const messages = [];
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
    const response = await fetch("/api/snapshot", { signal: controller.signal, cache: "no-store" });
    if (!response.ok) throw new Error("Snapshot unavailable");
    const data = await response.json();
    renderBenchmark(data);
    renderRuns(data);
    renderExperiments(data);
    renderLiterature(data);
    latest = data;
    disconnected = false;
  } catch {
    disconnected = true;
    if (!latest) {
      text("swarm-empty-title", "Awaiting connection");
      text("exp-empty-title", "Awaiting connection");
      text("lit-empty-title", "Awaiting connection");
    }
  } finally {
    renderNotice(latest);
    const time = latest ? new Date(latest.observed_at * 1000).toLocaleTimeString() : null;
    text("connection", disconnected ? (time ? `Offline · last seen ${time}` : "Disconnected") : `Updated ${time}`);
    byId("connection").dataset.tone = disconnected ? "warn" : "";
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
      return (
        event.clientX < rect.left ||
        event.clientX > rect.right ||
        event.clientY < rect.top ||
        event.clientY > rect.bottom
      );
    };
    let pressedOutside = false;
    litDialog.addEventListener("pointerdown", (event) => {
      pressedOutside = outsideDialog(event);
    });
    litDialog.addEventListener("pointerup", (event) => {
      if (pressedOutside && outsideDialog(event)) litDialog.close();
      pressedOutside = false;
    });
  }
}

byId("refresh").addEventListener("click", refresh);
byId("status-filter").addEventListener("change", () => { if (latest) renderExperiments(latest); });
byId("literature-filter").addEventListener("change", () => { if (latest) renderLiterature(latest); });
document.addEventListener("visibilitychange", () => { if (document.hidden) schedule(); else refresh(); });
refresh();
