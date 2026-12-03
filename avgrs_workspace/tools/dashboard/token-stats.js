"use strict";

const byId = (id) => document.getElementById(id);
const numberFormat = new Intl.NumberFormat();
const dateFormat = new Intl.DateTimeFormat(undefined, {dateStyle: "medium", timeStyle: "medium"});
const percentFormat = new Intl.NumberFormat(undefined, {style: "percent", maximumFractionDigits: 1});
const number = (value) => value == null ? "—" : numberFormat.format(value);
const date = (value) => dateFormat.format(value * 1000);
const roleName = (role) => role === "preflight" ? "Preflight" : role[0].toUpperCase() + role.slice(1);
let before = null;
let next = null;
let activeRequest;

function cell(primary, secondary) {
  const td = document.createElement("td");
  td.textContent = primary;
  if (secondary) {
    const detail = document.createElement("small");
    detail.textContent = secondary;
    td.append(detail);
  }
  return td;
}

function row(...cells) {
  const tr = document.createElement("tr");
  tr.append(...cells);
  return tr;
}

function emptyRow(text, columns) {
  const item = cell(text);
  item.colSpan = columns;
  return row(item);
}

function share(part, total) {
  const td = cell("");
  if (!total) {
    td.textContent = "—";
    return td;
  }
  const meter = document.createElement("meter");
  meter.value = part / total;
  meter.setAttribute("aria-hidden", "true");
  td.append(meter, percentFormat.format(meter.value));
  return td;
}

function render(data, batch) {
  const choices = data.batches.map(({batch_id, latest}) => new Option(`${batch_id.slice(0, 15)} · ${date(latest)}`, batch_id));
  byId("batch").replaceChildren(new Option("All batches", ""), ...choices);
  byId("batch").value = batch;
  byId("sample").hidden = data.source !== "sample" || !data.batches.length;

  const input = data.roles.reduce((sum, item) => sum + item.input_tokens, 0);
  const cachedInput = data.roles.reduce((sum, item) =>
    item.cached_tokens == null ? sum : (sum ?? 0) + item.cached_tokens, null);
  const output = data.roles.reduce((sum, item) => sum + item.output_tokens, 0);
  const events = data.roles.reduce((sum, item) => sum + item.events, 0);
  const incomplete = data.roles.reduce((sum, item) => sum + item.incomplete, 0);
  byId("input").textContent = number(events ? input : null);
  byId("cached-input").textContent = number(cachedInput);
  byId("output").textContent = number(events ? output : null);
  byId("total").textContent = number(events ? input + output : null);
  byId("event-count").textContent = number(events);
  byId("status").textContent = incomplete
    ? `${number(incomplete)} events have incomplete token counts. Totals include reported counts only.`
    : (events ? "" : "No usage recorded for this selection.");

  const roles = data.roles.map((item) => {
    const total = item.input_tokens + item.output_tokens;
    return row(cell(roleName(item.role)), share(total, input + output), cell(number(item.input_tokens)),
      cell(number(item.cached_tokens)), cell(number(item.output_tokens)), cell(number(total)), cell(number(item.events)));
  });
  byId("roles").replaceChildren(...(roles.length ? roles : [emptyRow("No role totals available.", 7)]));

  const rows = data.events.map((item) => {
    const batchCell = cell(item.batch_id.slice(0, 15),
      item.workflow_id === item.batch_id ? "" : `Workflow ${item.workflow_id.slice(0, 15)}`);
    batchCell.title = item.workflow_id === item.batch_id ? item.batch_id : `${item.batch_id} / ${item.workflow_id}`;
    return row(cell(date(item.recorded_at)), cell(roleName(item.role), item.assignment), batchCell,
      cell(item.experiment || "—"), cell(item.model, `${item.provider} · ${item.harness}`),
      cell(number(item.input_tokens)), cell(number(item.output_tokens)), cell(number(item.cached_tokens)));
  });
  byId("events").replaceChildren(...(rows.length ? rows : [emptyRow("No usage events to show.", 8)]));
  byId("event-list").scrollTop = 0;
  next = data.next;
  byId("older").disabled = next === null;
  byId("newest").disabled = before === null;
}

async function refresh() {
  activeRequest?.abort();
  const request = new AbortController();
  activeRequest = request;
  const batch = byId("batch").value;
  const params = new URLSearchParams({source: byId("source").value, batch});
  if (before !== null) params.set("before", before);
  try {
    const response = await fetch(`/api/token-stats?${params}`, {signal: request.signal});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (!request.signal.aborted) render(data, batch);
  } catch (error) {
    if (!request.signal.aborted) byId("status").textContent = "Token stats could not be loaded. Refresh to retry.";
  }
}

byId("source").addEventListener("change", () => {
  byId("batch").value = "";
  before = null;
  refresh();
});
byId("batch").addEventListener("change", () => { before = null; refresh(); });
byId("refresh").addEventListener("click", refresh);
byId("newest").addEventListener("click", () => { before = null; refresh(); });
byId("older").addEventListener("click", () => { before = next; refresh(); });
refresh();
