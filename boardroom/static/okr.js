"use strict";

const TOKEN_KEY = "boardroom.token";
const SVG = "http://www.w3.org/2000/svg";
const HEIGHT = 180;
const MIN_WIDTH = 240;
const PAD = { top: 12, right: 16, bottom: 24, left: 48 };
const DAY_MS = 86400000;
const state = { charts: [], days: 90, generatedAt: null };

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs || {})) {
    if (name === "class") node.className = value;
    else node.setAttribute(name, value);
  }
  for (const child of children) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function svg(tag, attrs) {
  const node = document.createElementNS(SVG, tag);
  for (const [name, value] of Object.entries(attrs || {})) node.setAttribute(name, String(value));
  return node;
}

function formatNumber(value) {
  if (value === null || value === undefined) return "–";
  const abs = Math.abs(value);
  const digits = abs >= 100 ? 0 : abs >= 10 ? 1 : 2;
  return Number(value.toFixed(digits)).toLocaleString();
}

function withUnit(value, unit) {
  const text = formatNumber(value);
  if (!unit) return text;
  return unit === "%" ? `${text}%` : `${text} ${unit}`;
}

function dayTime(day) {
  return Date.parse(`${day}T00:00:00Z`);
}

function shortDay(day) {
  return new Date(dayTime(day)).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
}

function longDay(day) {
  return new Date(dayTime(day)).toLocaleDateString(undefined, {
    weekday: "short", year: "numeric", month: "short", day: "numeric", timeZone: "UTC",
  });
}

function niceTicks(low, high, count) {
  if (low === high) {
    const pad = Math.abs(low) * 0.1 || 1;
    low -= pad;
    high += pad;
  }
  const raw = (high - low) / count;
  const power = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * power).find((s) => s >= raw);
  const start = Math.floor(low / step) * step;
  const ticks = [];
  for (let tick = start; tick <= high + step * 0.5; tick += step) ticks.push(Number(tick.toPrecision(12)));
  if (ticks[ticks.length - 1] < high) ticks.push(ticks[ticks.length - 1] + step);
  return ticks;
}

function visiblePoints(chart) {
  const points = chart.points;
  if (!state.days || !points.length) return points;
  const end = dayTime(points[points.length - 1].day);
  const from = end - (state.days - 1) * DAY_MS;
  return points.filter((point) => dayTime(point.day) >= from);
}

function latest(points) {
  for (let i = points.length - 1; i >= 0; i -= 1) if (points[i].value !== null) return points[i];
  return null;
}

function onTarget(chart, value) {
  if (chart.target === null || value === null) return null;
  return chart.better === "lower" ? value <= chart.target : value >= chart.target;
}

function staleText(chart, now) {
  const worked = chart.stale.last_success_at
    ? `last worked ${longDay(chart.stale.last_success_at.slice(0, 10))}` : "has never worked";
  const why = chart.stale.reason === "failing" ? "failed on its last run" : "has missed its runs";
  const value = now ? `Last value: ${longDay(now.day)}.` : "No value collected yet.";
  return `${value} The job that fills this chart ${why} (${worked}).`;
}

function targetText(chart) {
  if (chart.target === null) return "No target set";
  const sign = chart.better === "lower" ? "≤" : "≥";
  const by = chart.target_date ? ` by ${chart.target_date}` : "";
  return `Target ${sign} ${withUnit(chart.target, chart.unit)}${by}`;
}

function detailRows(detail) {
  const rows = [];
  if (!detail || typeof detail !== "object") return rows;
  for (const [name, value] of Object.entries(detail)) {
    if (name === "rule" || value === null || typeof value === "object") continue;
    rows.push([name.replace(/_/g, " "), typeof value === "number" ? formatNumber(value) : String(value)]);
  }
  return rows.slice(0, 8);
}

function buildPlot(chart, points, width) {
  const wrap = el("div", { class: "plot" });
  const values = points.filter((p) => p.value !== null);
  if (!values.length) {
    wrap.append(el("div", { class: "empty" }, chart.points.length ? "No values in this range" : "No values yet"));
    return wrap;
  }
  const domain = values.map((p) => p.value);
  if (chart.target !== null) domain.push(chart.target);
  const ticks = niceTicks(Math.min(...domain), Math.max(...domain), 4);
  const yLow = ticks[0];
  const yHigh = ticks[ticks.length - 1];
  const first = dayTime(points[0].day);
  const last = dayTime(points[points.length - 1].day);
  const innerW = width - PAD.left - PAD.right;
  const innerH = HEIGHT - PAD.top - PAD.bottom;
  const x = (day) => PAD.left + (last === first ? innerW / 2 : ((dayTime(day) - first) / (last - first)) * innerW);
  const y = (value) => PAD.top + innerH - ((value - yLow) / (yHigh - yLow)) * innerH;

  const root = svg("svg", {
    viewBox: `0 0 ${width} ${HEIGHT}`, width: width, height: HEIGHT, role: "img", tabindex: 0,
    "aria-label": `${chart.title}: ${values.length} daily values. Use the arrow keys to read them.`,
  });
  for (const tick of ticks) {
    root.append(svg("line", { class: tick === yLow ? "baseline" : "gridline", x1: PAD.left, x2: width - PAD.right, y1: y(tick), y2: y(tick) }));
    const label = svg("text", { class: "tick", x: PAD.left - 6, y: y(tick) + 4, "text-anchor": "end" });
    label.textContent = formatNumber(tick);
    root.append(label);
  }
  const xLabels = points.length > 1 ? [points[0], points[points.length - 1]] : [points[0]];
  xLabels.forEach((point, index) => {
    const anchor = xLabels.length === 1 ? "middle" : index === 0 ? "start" : "end";
    const label = svg("text", { class: "tick", x: x(point.day), y: HEIGHT - 6, "text-anchor": anchor });
    label.textContent = shortDay(point.day);
    root.append(label);
  });
  if (chart.target !== null) {
    root.append(svg("line", { class: "goal", x1: PAD.left, x2: width - PAD.right, y1: y(chart.target), y2: y(chart.target) }));
    const label = svg("text", { class: "goal-label", x: width - PAD.right, y: y(chart.target) - 4, "text-anchor": "end" });
    label.textContent = `Target ${withUnit(chart.target, chart.unit)}`;
    root.append(label);
  }
  let path = "";
  let open = false;
  let previous = null;
  for (const point of points) {
    const gap = previous && dayTime(point.day) - dayTime(previous.day) > DAY_MS;
    if (point.value === null || gap) open = false;
    if (point.value !== null) {
      path += `${open ? "L" : "M"}${x(point.day).toFixed(1)},${y(point.value).toFixed(1)}`;
      open = true;
    }
    previous = point;
  }
  root.append(svg("path", { class: "line", d: path }));
  for (const point of values) {
    const before = points[points.indexOf(point) - 1];
    const after = points[points.indexOf(point) + 1];
    const isolated = (!before || before.value === null || dayTime(point.day) - dayTime(before.day) > DAY_MS)
      && (!after || after.value === null || dayTime(after.day) - dayTime(point.day) > DAY_MS);
    if (isolated) root.append(svg("circle", { class: "single", cx: x(point.day), cy: y(point.value), r: 3 }));
  }
  const cross = svg("line", { class: "cross", y1: PAD.top, y2: PAD.top + innerH, visibility: "hidden" });
  const dot = svg("circle", { class: "dot", r: 5, visibility: "hidden" });
  root.append(cross, dot);
  wrap.append(root);
  const tip = el("div", { class: "tip", hidden: "" });
  wrap.append(tip);

  let current = values.length - 1;
  function show(index) {
    current = Math.max(0, Math.min(values.length - 1, index));
    const point = values[current];
    const px = x(point.day);
    const py = y(point.value);
    cross.setAttribute("x1", px);
    cross.setAttribute("x2", px);
    dot.setAttribute("cx", px);
    dot.setAttribute("cy", py);
    cross.setAttribute("visibility", "visible");
    dot.setAttribute("visibility", "visible");
    tip.replaceChildren(
      el("div", {}, el("span", { class: "key" }), el("strong", {}, withUnit(point.value, chart.unit))),
      el("div", {}, longDay(point.day)),
    );
    const status = chart.stale && current === values.length - 1 ? null : onTarget(chart, point.value);
    if (status !== null) tip.append(el("div", {}, status ? "✓ On target" : "✕ Off target"));
    const rows = detailRows(point.detail);
    if (rows.length) {
      const list = el("dl");
      for (const [name, value] of rows) list.append(el("dt", {}, name), el("dd", {}, value));
      tip.append(list);
    }
    if (point.detail && typeof point.detail.rule === "string") tip.append(el("p", { class: "rule" }, point.detail.rule));
    tip.hidden = false;
    const scale = root.getBoundingClientRect().width / width;
    const left = px * scale;
    const tipWidth = tip.offsetWidth;
    const room = wrap.clientWidth;
    tip.style.left = `${Math.max(0, Math.min(room - tipWidth, left > room / 2 ? left - tipWidth - 12 : left + 12))}px`;
    tip.style.top = `${Math.max(0, Math.min(HEIGHT - tip.offsetHeight, py * scale - tip.offsetHeight / 2))}px`;
  }
  function hide() {
    cross.setAttribute("visibility", "hidden");
    dot.setAttribute("visibility", "hidden");
    tip.hidden = true;
  }
  function nearest(event) {
    const box = root.getBoundingClientRect();
    const px = ((event.clientX - box.left) / box.width) * width;
    let best = 0;
    values.forEach((point, index) => {
      if (Math.abs(x(point.day) - px) < Math.abs(x(values[best].day) - px)) best = index;
    });
    return best;
  }
  root.addEventListener("pointermove", (event) => show(nearest(event)));
  root.addEventListener("pointerdown", (event) => show(nearest(event)));
  root.addEventListener("pointerleave", hide);
  root.addEventListener("focus", () => show(current));
  root.addEventListener("blur", hide);
  root.addEventListener("keydown", (event) => {
    const moves = { ArrowLeft: -1, ArrowRight: 1, Home: -Infinity, End: Infinity };
    if (!(event.key in moves)) return;
    event.preventDefault();
    const step = moves[event.key];
    show(Number.isFinite(step) ? current + step : step < 0 ? 0 : values.length - 1);
  });
  return wrap;
}

function buildTable(chart, points) {
  const body = el("tbody");
  for (const point of [...points].reverse()) {
    body.append(el("tr", {}, el("td", {}, point.day), el("td", { class: "num" }, withUnit(point.value, chart.unit))));
  }
  const table = el("table", {}, el("thead", {}, el("tr", {}, el("th", {}, "Day"), el("th", { class: "num" }, "Value"))), body);
  return el("details", {}, el("summary", {}, "Table"), el("div", { class: "scroll" }, table));
}

function buildCard(chart) {
  const points = visiblePoints(chart);
  const now = latest(chart.points);
  const card = el("article", { class: chart.stale ? "card stale" : "card", id: chart.key });
  if (chart.objective) card.append(el("p", { class: "objective" }, chart.objective));
  card.append(el("h3", {}, chart.title));
  const headline = el("div", { class: "headline" });
  const value = el("span", { class: "value" }, now ? formatNumber(now.value) : "–");
  if (now && chart.unit) value.append(el("small", {}, chart.unit));
  headline.append(value, el("span", { class: "target" }, targetText(chart)));
  const status = now ? onTarget(chart, now.value) : null;
  if (chart.stale) {
    headline.append(el("span", { class: "status warn" }, "⚠ Not up to date"));
  } else if (status !== null) {
    headline.append(el("span", { class: `status ${status ? "good" : "bad"}` }, status ? "✓ On target" : "✕ Off target"));
  }
  card.append(headline);
  if (chart.stale) card.append(el("p", { class: "sub" }, staleText(chart, now)));
  else if (now) card.append(el("p", { class: "sub" }, `Latest: ${longDay(now.day)}`));
  const slot = el("div", { class: "plot-slot" });
  slot.chart = chart;
  slot.points = points;
  card.append(slot);
  if (points.length) card.append(buildTable(chart, points));
  return card;
}

function drawPlots() {
  for (const slot of document.querySelectorAll(".plot-slot")) {
    const width = Math.max(MIN_WIDTH, Math.floor(slot.clientWidth));
    slot.replaceChildren(buildPlot(slot.chart, slot.points, width));
  }
}

function render() {
  const main = document.getElementById("charts");
  const okrs = state.charts.filter((chart) => chart.okr_id !== null);
  const series = state.charts.filter((chart) => chart.okr_id === null);
  main.replaceChildren();
  if (okrs.length) {
    main.append(el("h2", {}, "OKRs"), el("div", { class: "grid" }, ...okrs.map(buildCard)));
  }
  if (series.length) {
    main.append(el("h2", {}, okrs.length ? "Collected series without an OKR" : "Collected series"),
      el("div", { class: "grid" }, ...series.map(buildCard)));
  }
  drawPlots();
  if (!state.charts.length) main.append(el("p", { class: "sub" }, "No OKRs or collected series yet."));
  for (const button of document.querySelectorAll("#filters button")) {
    button.setAttribute("aria-pressed", String(Number(button.dataset.days) === state.days));
  }
  if (state.generatedAt) {
    const stale = state.charts.filter((chart) => chart.stale).length;
    const warning = stale ? ` ${stale} of ${state.charts.length} charts not up to date.` : "";
    document.getElementById("updated").textContent = `Daily values with history. Loaded ${state.generatedAt.toLocaleString()}.${warning}`;
  }
}

function showLogin(message) {
  document.getElementById("login").hidden = false;
  document.getElementById("filters").hidden = true;
  document.getElementById("forget").hidden = true;
  document.getElementById("charts").replaceChildren();
  document.getElementById("login-error").textContent = message || "";
}

async function load() {
  const token = localStorage.getItem(TOKEN_KEY);
  if (!token) {
    showLogin("");
    return;
  }
  let response;
  try {
    response = await fetch("/okr/data", { headers: { Authorization: `Bearer ${token}` }, cache: "no-store" });
  } catch (error) {
    showLogin("Boardroom could not be reached. Try again.");
    return;
  }
  if (response.status === 401) {
    localStorage.removeItem(TOKEN_KEY);
    showLogin("That token was not accepted.");
    return;
  }
  if (!response.ok) {
    showLogin(`Boardroom answered ${response.status}. Try again later.`);
    return;
  }
  const body = await response.json();
  state.charts = body.charts;
  state.generatedAt = new Date();
  document.getElementById("login").hidden = true;
  document.getElementById("filters").hidden = false;
  document.getElementById("forget").hidden = false;
  render();
}

function start() {
  const params = new URLSearchParams(location.search);
  const days = Number(params.get("days"));
  if ([0, 30, 90, 365].includes(days) && params.has("days")) state.days = days;
  document.getElementById("login").addEventListener("submit", (event) => {
    event.preventDefault();
    const input = document.getElementById("token");
    localStorage.setItem(TOKEN_KEY, input.value.trim());
    input.value = "";
    load();
  });
  document.getElementById("forget").addEventListener("click", () => {
    localStorage.removeItem(TOKEN_KEY);
    showLogin("");
  });
  document.getElementById("filters").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-days]");
    if (!button) return;
    state.days = Number(button.dataset.days);
    const url = new URL(location.href);
    url.searchParams.set("days", String(state.days));
    history.replaceState(null, "", url);
    render();
  });
  let pending = null;
  let lastWidth = window.innerWidth;
  window.addEventListener("resize", () => {
    if (window.innerWidth === lastWidth) return;
    lastWidth = window.innerWidth;
    clearTimeout(pending);
    pending = setTimeout(drawPlots, 150);
  });
  load();
}

start();
