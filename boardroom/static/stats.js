"use strict";

const OWN_LABEL = "boardroom.";
const STATS_LABEL = "bullpen.";
const STATS_PATH = "/api/model-stats";
const STATS_TIMEOUT_MS = 10000;
const TOKENS_PER_K = 1000;
const PERCENT = 100;
const SMALLEST_BAR = 2;
const CLAUDE_MODEL = /^claude-([a-z]+)-(\d+)-(\d+)(?:-\d{8})?$/;
const SIZES = [
  { size: "small", label: "Small tickets", note: "size 1 to 3" },
  { size: "medium", label: "Medium tickets", note: "size 4 to 5" },
  { size: "large", label: "Large tickets", note: "size 6 and up" },
  { size: "unrated", label: "Tickets with no size", note: "" },
];
const MEASURES = [
  { field: "newTokens", label: "New tokens", format: formatTokens, bar: true },
  { field: "minutes", label: "Run time", format: formatMinutes, bar: true },
  { field: "costUsd", label: "List price", format: formatPrice, bar: true },
  { field: "finishedShare", label: "Finished", format: formatShare, bar: false },
  { field: "retryShare", label: "Retried", format: formatShare, bar: false },
];

function formatTokens(tokens) {
  return tokens < TOKENS_PER_K ? String(Math.round(tokens)) : `${Math.round(tokens / TOKENS_PER_K)}k`;
}

function formatMinutes(minutes) {
  return `${Math.round(minutes)} min`;
}

function formatPrice(dollars) {
  return `$${dollars.toFixed(2)}`;
}

function formatShare(share) {
  return `${Math.round(share * PERCENT)}%`;
}

function statsOrigin() {
  const { protocol, host } = window.location;
  return host.startsWith(OWN_LABEL) ? `${protocol}//${STATS_LABEL}${host.slice(OWN_LABEL.length)}` : null;
}

function modelVersionName(model) {
  const match = CLAUDE_MODEL.exec(model);
  if (!match) return modelName(model);
  const [, family, major, minor] = match;
  return `${modelName(family)} ${major}.${minor}`;
}

function largestValue(rows, field) {
  return Math.max(...rows.map((row) => row[field].value ?? 0));
}

function buildBar(value, largest) {
  const fill = el("span", {});
  fill.style.width = `${largest === 0 ? 0 : Math.max(SMALLEST_BAR, (value / largest) * PERCENT)}%`;
  return el("span", { class: "bar", "aria-hidden": "true" }, fill);
}

function buildSample(result) {
  if (result.smallSample) return el("small", { class: "few" }, `n ${result.n}, small sample`);
  return el("small", {}, `n ${result.n}`);
}

function buildMeasure(measure, result, largest) {
  const cell = el("td", { "data-label": measure.label });
  if (result.value === null) {
    cell.append(el("span", { class: "quiet" }, "No data"));
    return cell;
  }
  if (result.smallSample) cell.classList.add("small-sample");
  if (measure.bar) cell.append(buildBar(result.value, largest));
  cell.append(el("span", { class: "figure" }, el("span", { class: "number" }, measure.format(result.value)), buildSample(result)));
  return cell;
}

function buildStatsRow(row, largest) {
  const cells = MEASURES.map((measure) => buildMeasure(measure, row[measure.field], largest[measure.field]));
  return el("tr", {}, el("th", { scope: "row" }, modelVersionName(row.model)), ...cells);
}

function buildSizeGroup({ size, label, note }, rows, largest) {
  const matching = rows.filter((row) => row.size === size);
  if (!matching.length) return [];
  const heading = el("th", { colspan: String(MEASURES.length + 1), scope: "rowgroup" }, label, el("small", {}, note));
  return [el("tbody", {},
    el("tr", { class: "group" }, heading),
    ...matching.map((row) => buildStatsRow(row, largest)))];
}

function buildStatsTable(rows) {
  const largest = Object.fromEntries(MEASURES.map(({ field }) => [field, largestValue(rows, field)]));
  const head = el("tr", {}, el("th", {}, "Model"), ...MEASURES.map(({ label }) => el("th", {}, label)));
  const groups = SIZES.flatMap((group) => buildSizeGroup(group, rows, largest));
  return el("table", { class: "stats" }, el("thead", {}, head), ...groups);
}

async function readStats(origin) {
  const response = await fetch(origin + STATS_PATH, {
    cache: "no-store",
    credentials: "omit",
    redirect: "error",
    signal: AbortSignal.timeout(STATS_TIMEOUT_MS),
  });
  if (!response.ok) throw new Error(`stats answered ${response.status}`);
  return response.json();
}

function showStatsNote(text) {
  byId("stats").replaceChildren(el("p", { class: "quiet" }, text));
}

function showStats(stats) {
  const table = stats.rows.length ? buildStatsTable(stats.rows) : null;
  byId("stats-period").textContent = `last ${stats.days} days`;
  if (table) byId("stats").replaceChildren(el("div", { class: "card" }, table));
  else showStatsNote("No tickets yet.");
}

async function loadStats() {
  const origin = statsOrigin();
  if (!origin) {
    showStatsNote("Not available at this address.");
    return;
  }
  try {
    showStats(await readStats(origin));
  } catch (error) {
    console.error(error);
    showStatsNote("Not available right now.");
  }
}

loadStats();
