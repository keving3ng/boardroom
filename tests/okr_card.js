"use strict";
// Runs boardroom/static/okr.js on a minimal DOM. Reads the /okr/data body on stdin and prints the text of the
// first card, of its tooltip on the newest value, and of the line under the page title.
const fs = require("fs");
const path = require("path");
const vm = require("vm");

class Node {
  constructor(tag, text) {
    Object.assign(this, { tag, text: text || "", children: [], attrs: {}, style: {}, dataset: {}, on: {}, className: "" });
    Object.assign(this, { clientWidth: 400, offsetWidth: 100, offsetHeight: 50 });
  }
  setAttribute(name, value) { this.attrs[name] = value; }
  append(...nodes) { this.children.push(...nodes.map((n) => (n instanceof Node ? n : new Node("#text", String(n))))); }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  addEventListener(name, handler) { this.on[name] = handler; }
  getBoundingClientRect() { return { left: 0, width: 400 }; }
  get textContent() { return this.text + this.children.map((c) => c.textContent).join(" "); }
  set textContent(value) { this.children = []; this.text = value; }
  all(test) { return [...(test(this) ? [this] : []), ...this.children.flatMap((c) => c.all(test))]; }
}

const hasClass = (name) => (node) => node.className.split(" ").includes(name);
const byId = {};
const document = {
  createElement: (tag) => new Node(tag),
  createElementNS: (_, tag) => new Node(tag),
  createTextNode: (text) => new Node("#text", text),
  getElementById: (id) => (byId[id] = byId[id] || new Node(id)),
  querySelectorAll: (selector) => (selector === ".plot-slot" ? document.getElementById("charts").all(hasClass("plot-slot")) : []),
};
const body = JSON.parse(fs.readFileSync(0, "utf8"));
class EnglishDate extends Date {
  toLocaleDateString(_, options) { return super.toLocaleDateString("en-US", options); }
}
vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../boardroom/static/okr.js"), "utf8"), {
  document, Node, URLSearchParams, Date: EnglishDate,
  window: { innerWidth: 800, addEventListener() {} },
  location: { search: "" },
  localStorage: { getItem: () => "token" },
  fetch: async () => ({ ok: true, status: 200, json: async () => body }),
});
setImmediate(() => {
  const card = byId.charts.all(hasClass("card"))[0];
  const text = card.textContent;
  const plot = card.all((node) => node.tag === "svg")[0];
  if (plot) plot.on.focus();
  const tip = card.all(hasClass("tip"))[0];
  process.stdout.write(JSON.stringify({ card: text, tip: tip ? tip.textContent : "", updated: byId.updated.textContent }));
});
