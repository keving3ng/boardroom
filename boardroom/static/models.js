"use strict";

const KEY_STORAGE = "boardroom.owner-key";
const CAPABILITY = "model_settings";
const SETTINGS_PATH = "/model-settings";
const UNDO_PATH = "/model-settings/undo";
const UNAUTHORIZED = 401;
const FORBIDDEN = 403;
const CONFLICT = 409;
const HISTORY_SHOWN = 10;
const MESSAGE_MS = 5000;
const UNREACHABLE = "Boardroom could not be reached.";
const KEY_REFUSED = "That key was not accepted.";

const MODEL_NAMES = {
  opus: "Opus",
  sonnet: "Sonnet",
  haiku: "Haiku",
  "gpt-6.3-astra": "GPT-6.3 Astra",
  "gpt-6.2-sol": "GPT-6.2 Sol",
  "gpt-6-luna": "GPT-6 Luna",
};
const FALLBACKS = { opus: "Opus 5.5", sonnet: "Sonnet 5.5" };
const TICKET_SONNET_FALLBACK = "Opus near the Sonnet limit; else Sonnet 5.5";
const GROUPS = [
  {
    name: "Claude",
    rows: [
      { role: "ticket_default", label: "Ticket runs", ticket: true },
      { role: "ticket_small", label: "Small clear tickets", ticket: true },
      { role: "ticket_visual", label: "Visual work", note: "Frontier model", ticket: true },
      { role: "release_reviewer", label: "Release reviewer", note: "Reviews stay on Opus" },
      { role: "close_judge", label: "Close judge", note: "Reviews stay on Opus" },
      { role: "leon", label: "Leon" },
      { role: "triage", label: "Triage" },
      { role: "router", label: "Message router" },
      { role: "reports", label: "Weekly reports" },
      { role: "blog", label: "Blog drafts" },
    ],
  },
  {
    name: "ChatGPT",
    rows: [
      { role: "chatgpt_advisor", label: "Advisor" },
      { role: "chatgpt_implementer", label: "Implementer" },
    ],
  },
];
const ROWS = GROUPS.flatMap((group) => group.rows);

const state = { settings: null, key: null, saving: false, messageTimer: null };

function byId(id) {
  return document.getElementById(id);
}

function el(tag, attributes, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  node.append(...children);
  return node;
}

function modelName(model) {
  return MODEL_NAMES[model] ?? model;
}

function roleLabel(role) {
  return ROWS.find((row) => row.role === role)?.label ?? role;
}

function fallbackText(row, model) {
  if (row.ticket && model === "sonnet") return TICKET_SONNET_FALLBACK;
  return FALLBACKS[model] ?? "None";
}

function formatTime(timestamp) {
  return new Date(timestamp).toLocaleString(undefined, {
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  });
}

function showMessage(text) {
  clearTimeout(state.messageTimer);
  byId("message").textContent = text;
  state.messageTimer = setTimeout(() => byId("message").replaceChildren(), MESSAGE_MS);
}

function buildSelect(row, model) {
  const select = el("select", { id: `model-${row.role}`, "aria-label": `Model for ${row.label}` });
  for (const choice of state.settings.choices[row.role]) select.append(new Option(modelName(choice), choice));
  select.value = model;
  select.disabled = state.saving;
  select.addEventListener("change", () => changeModel(row, select.value));
  return select;
}

function buildUndo() {
  const button = el("button", { type: "button", "aria-label": "Undo last change" }, "Undo");
  button.disabled = state.saving;
  button.addEventListener("click", undoChange);
  return button;
}

function buildLastChange(role) {
  const last = state.settings.last_changes[role];
  if (!last) return el("span", { class: "quiet" }, "Never changed");
  const cell = el("div", { class: "changed" }, el("span", {}, formatTime(last.changed_at)));
  if (state.key && last.revision === state.settings.revision) cell.append(buildUndo());
  return cell;
}

function buildRow(row) {
  const model = state.settings.models[row.role];
  const work = el("th", { scope: "row", class: "work" }, row.label);
  if (row.note) work.append(el("small", {}, row.note));
  return el("tr", {},
    work,
    el("td", { class: "model" }, state.key ? buildSelect(row, model) : modelName(model)),
    el("td", { class: "fallback", "data-label": "Fallback" }, fallbackText(row, model)),
    el("td", { "data-label": "Last change" }, buildLastChange(row.role)));
}

function buildGroup(group) {
  const head = el("tr", {},
    el("th", { class: "work" }, "Work"),
    el("th", { class: "model" }, "Model"),
    el("th", { class: "fallback" }, "Fallback"),
    el("th", {}, "Last change"));
  const table = el("table", { class: "set" },
    el("thead", {}, head), el("tbody", {}, ...group.rows.map(buildRow)));
  return [el("h2", {}, group.name), el("div", { class: "card" }, table)];
}

function changeText(entry) {
  const changes = entry.changes.map(
    (change) => `${roleLabel(change.role)}: ${modelName(change.from)} → ${modelName(change.to)}`);
  const text = changes.join(", ");
  return entry.role === "undo" ? `Undo. ${text}` : text;
}

function buildHistoryEntry(entry) {
  return el("li", {},
    el("span", { class: "quiet when" }, formatTime(entry.changed_at)),
    el("span", {}, changeText(entry)),
    el("span", { class: "quiet" }, entry.changed_by));
}

function renderHistory() {
  const recent = state.settings.history.slice(0, HISTORY_SHOWN);
  if (!recent.length) {
    byId("history").replaceChildren();
    return;
  }
  const list = el("ul", { class: "history" }, ...recent.map(buildHistoryEntry));
  byId("history").replaceChildren(el("h2", {}, "Recent changes"), el("div", { class: "card" }, list));
}

function renderAccess() {
  const unlocked = state.key !== null;
  byId("view-only").hidden = unlocked;
  byId("enter-key").hidden = unlocked;
  byId("forget-key").hidden = !unlocked;
  if (unlocked) showKeyForm(false);
}

function render() {
  renderAccess();
  if (!state.settings) return;
  byId("settings").replaceChildren(...GROUPS.flatMap(buildGroup));
  renderHistory();
}

function showLoadFailure() {
  const retry = el("button", { type: "button" }, "Try again");
  retry.addEventListener("click", refresh);
  byId("settings").replaceChildren(el("p", { role: "alert" }, "The settings could not be loaded."), retry);
}

function showKeyForm(open) {
  byId("unlock").hidden = !open;
  byId("enter-key").setAttribute("aria-expanded", String(open));
  byId("key-error").textContent = "";
}

async function readSettings() {
  const response = await fetch(SETTINGS_PATH, { cache: "no-store" });
  if (!response.ok) throw new Error(`settings answered ${response.status}`);
  return response.json();
}

async function refresh() {
  try {
    state.settings = await readSettings();
  } catch (error) {
    console.error(error);
    if (!state.settings) {
      showLoadFailure();
      return;
    }
    showMessage(UNREACHABLE);
  }
  render();
}

async function keyCanChange(key) {
  const response = await fetch("/whoami", { headers: { Authorization: `Bearer ${key}` }, cache: "no-store" });
  if (response.status === UNAUTHORIZED) return false;
  if (!response.ok) throw new Error(`key check answered ${response.status}`);
  const caller = await response.json();
  return caller.capabilities.includes(CAPABILITY);
}

function forgetKey() {
  localStorage.removeItem(KEY_STORAGE);
  state.key = null;
}

async function restoreKey() {
  const saved = localStorage.getItem(KEY_STORAGE);
  if (!saved) return;
  try {
    if (await keyCanChange(saved)) {
      state.key = saved;
      return;
    }
    forgetKey();
    showMessage(KEY_REFUSED);
  } catch (error) {
    console.error(error);
    showMessage(UNREACHABLE);
  }
}

async function unlock(event) {
  event.preventDefault();
  const key = byId("key").value.trim();
  byId("key").value = "";
  byId("key-error").textContent = "";
  try {
    if (!(await keyCanChange(key))) {
      byId("key-error").textContent = KEY_REFUSED;
      return;
    }
  } catch (error) {
    console.error(error);
    byId("key-error").textContent = UNREACHABLE;
    return;
  }
  localStorage.setItem(KEY_STORAGE, key);
  state.key = key;
  render();
}

function sendChange(path, body) {
  return fetch(path, {
    method: "POST",
    headers: { Authorization: `Bearer ${state.key}`, "Content-Type": "application/json" },
    body: JSON.stringify({ ...body, base_revision: state.settings.revision }),
  });
}

function refusalText(status) {
  if (status === CONFLICT) return "Not saved: the settings had already changed. Now up to date.";
  if (status === UNAUTHORIZED || status === FORBIDDEN) return KEY_REFUSED;
  return "Not saved.";
}

async function recoverFromRefusal(status) {
  if (status === UNAUTHORIZED || status === FORBIDDEN) forgetKey();
  await refresh();
  showMessage(refusalText(status));
}

async function save(path, body, savedText) {
  state.saving = true;
  render();
  try {
    const response = await sendChange(path, body);
    state.saving = false;
    if (!response.ok) {
      await recoverFromRefusal(response.status);
      return;
    }
    state.settings = await response.json();
    render();
    showMessage(savedText);
  } catch (error) {
    console.error(error);
    state.saving = false;
    await refresh();
    showMessage(UNREACHABLE);
  }
}

async function changeModel(row, model) {
  await save(SETTINGS_PATH, { role: row.role, model }, `${row.label}: ${modelName(model)}`);
  byId(`model-${row.role}`)?.focus();
}

async function undoChange() {
  const role = state.settings.history[0].changes[0]?.role;
  await save(UNDO_PATH, {}, "Undone");
  byId(`model-${role}`)?.focus();
}

async function start() {
  byId("unlock").addEventListener("submit", unlock);
  byId("enter-key").addEventListener("click", () => {
    showKeyForm(byId("unlock").hidden);
    byId("key").focus();
  });
  byId("forget-key").addEventListener("click", () => {
    forgetKey();
    render();
  });
  await restoreKey();
  await refresh();
}

start();
