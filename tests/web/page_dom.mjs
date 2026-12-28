// Runs the bet page's script (vezina/web/static/page.js) in node against a
// tiny fake DOM and a scripted API, for tests/web/test_page_script.py.
//
//   node page_dom.mjs <page.js> <scenario.json>
//
// The scenario is {state, steps}: `state` is embedded as the page's first
// state (#bet-state); each step is one of
//   ["click", id]  ["choose", id, value]  ["type", id, text]  ["check", id, on]
//   ["respond", "METHOD path", status, body]  (answers the oldest such request)
//   ["snap", label]
// Prints the snapshots as JSON: {label, title (the document's), active (the
// focused element's id, or "body"), requests (those not answered yet), ids
// ({id: {text, disabled, hidden}}, a checkbox's or radio's with `checked`
// too), selects ({id: [[value, text], ...]}: each menu's options), labels
// ({for: text}), alerts (role=alert texts), banner (the placed bet's)}.
import { readFileSync } from "node:fs";

const [script, scenarioPath] = process.argv.slice(2);
const scenario = JSON.parse(readFileSync(scenarioPath, "utf8"));

let doc;

class Node {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.parent = null;
    this._text = "";
    this._value = "";
  }
  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }
  getAttribute(name) {
    return name in this.attrs ? this.attrs[name] : null;
  }
  removeAttribute(name) {
    delete this.attrs[name];
  }
  get id() {
    return this.attrs.id || "";
  }
  get className() {
    return this.attrs.class || "";
  }
  set className(value) {
    this.attrs.class = value;
  }
  get classList() {
    return {
      toggle: (name, on) => {
        const names = new Set(this.className.split(" ").filter(Boolean));
        if (on) names.add(name);
        else names.delete(name);
        this.className = [...names].join(" ");
      },
    };
  }
  get disabled() {
    return "disabled" in this.attrs;
  }
  set disabled(on) {
    if (on) this.attrs.disabled = "";
    else delete this.attrs.disabled;
  }
  get hidden() {
    return "hidden" in this.attrs;
  }
  set hidden(on) {
    if (on) {
      this.attrs.hidden = "";
      if (contains(this, doc.activeElement)) doc.activeElement = doc.body; // a browser blurs it
    } else delete this.attrs.hidden;
  }
  get textContent() {
    return this._text + this.children.map((c) => (typeof c === "string" ? c : c.textContent)).join("");
  }
  set textContent(value) {
    this.children = [];
    this._text = String(value);
  }
  append(...nodes) {
    for (const node of nodes) {
      if (typeof node !== "string") node.parent = this;
      this.children.push(node);
    }
  }
  replaceChildren(...nodes) {
    if (contains(this, doc.activeElement) && doc.activeElement !== this) {
      doc.activeElement = doc.body; // the focused element left the page
    }
    this.children = [];
    this._text = "";
    this.append(...nodes);
  }
  addEventListener(type, listener) {
    (this.listeners[type] ||= []).push(listener);
  }
  dispatch(type) {
    for (const listener of this.listeners[type] || []) listener({ target: this });
  }
  /** As a browser: a disabled, hidden or detached element doesn't take the focus. */
  focus() {
    if (this.disabled || !contains(doc.body, this)) return;
    for (let node = this; node; node = node.parent) if (node.hidden) return;
    doc.activeElement = this;
  }
  options() {
    const found = [];
    walk(this, (node) => node.tagName === "OPTION" && found.push(node));
    return found;
  }
  get value() {
    if (this.tagName !== "SELECT") return this._value;
    const option = this.options().find((o) => o.selected) || this.options()[0];
    return option ? (option.getAttribute("value") ?? option.textContent) : "";
  }
  set value(value) {
    if (this.tagName !== "SELECT") {
      this._value = String(value);
      return;
    }
    for (const option of this.options()) option.selected = option.getAttribute("value") === String(value);
  }
}

function contains(outer, inner) {
  for (let node = inner; node; node = node.parent) if (node === outer) return true;
  return false;
}

function walk(node, visit) {
  for (const child of node.children) {
    if (typeof child === "string") continue;
    visit(child);
    walk(child, visit);
  }
}

doc = {
  title: "",
  hidden: false,
  listeners: {},
  body: new Node("body"),
  createElement: (tag) => new Node(tag),
  getElementById(id) {
    if (id === "bet-state") return { textContent: JSON.stringify({ state: scenario.state }) };
    let found = null;
    walk(doc.body, (node) => {
      if (!found && node.id === id) found = node;
    });
    return found;
  },
  addEventListener(type, listener) {
    (this.listeners[type] ||= []).push(listener);
  },
};
const main = new Node("main");
main.setAttribute("id", "page");
doc.body.append(main);
doc.activeElement = doc.body;
globalThis.document = doc;
globalThis.window = { location: { pathname: "/T" } };

const pending = []; // requests not answered yet: {name, body, answer}
globalThis.fetch = (url, init) =>
  new Promise((resolve) => {
    const name = `${init.method} ${url.replace("/T/api/", "")}`;
    const body = init.body ? JSON.parse(init.body) : null;
    pending.push({ name, body, answer: resolve });
  });

function respond(name, status, body) {
  const at = pending.findIndex((request) => request.name === name);
  if (at < 0) throw new Error(`no pending ${name}; pending: ${pending.map((r) => r.name)}`);
  const [request] = pending.splice(at, 1);
  request.answer({ ok: status >= 200 && status < 300, status, json: async () => body });
}

function element(id) {
  const found = doc.getElementById(id);
  if (!found) throw new Error(`no #${id}`);
  return found;
}

function snapshot(label) {
  const ids = {};
  const alerts = [];
  const labels = {};
  const selects = {};
  let banner = null;
  const controls = []; // every interactive element: a placed bet's page has none
  walk(doc.body, (node) => {
    if (["BUTTON", "INPUT", "SELECT", "TEXTAREA", "A"].includes(node.tagName)) controls.push(node.tagName);
    if (node.id) {
      ids[node.id] = { text: node.textContent, disabled: node.disabled, hidden: node.hidden };
      if (["checkbox", "radio"].includes(node.getAttribute("type"))) ids[node.id].checked = Boolean(node.checked);
      if (node.tagName === "SELECT") {
        selects[node.id] = node.options().map((o) => [o.getAttribute("value") ?? "", o.textContent]);
      }
    }
    if (node.tagName === "LABEL" && node.getAttribute("for")) labels[node.getAttribute("for")] = node.textContent;
    if (node.getAttribute("role") === "alert") alerts.push(node.textContent);
    if (node.className.split(" ").includes("banner")) banner = node.textContent;
  });
  const active = doc.activeElement === doc.body ? "body" : doc.activeElement.id || doc.activeElement.tagName;
  const requests = pending.map((r) => r.name);
  return { label, title: doc.title, active, requests, ids, selects, labels, alerts, banner, controls };
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 5));

await import(new URL(`file://${script}`));
await settle();
const snaps = [];
for (const [what, ...args] of scenario.steps) {
  if (what === "snap") snaps.push(snapshot(args[0]));
  else if (what === "respond") respond(...args);
  else if (what === "click") {
    const button = element(args[0]);
    if (button.disabled) throw new Error(`#${args[0]} is disabled`);
    button.dispatch("click");
  } else if (what === "choose") {
    const menu = element(args[0]);
    menu.value = args[1];
    menu.dispatch("change");
  } else if (what === "check") {
    const box = element(args[0]);
    box.checked = Boolean(args[1]);
    box.dispatch("change");
  } else if (what === "type") {
    const input = element(args[0]);
    input.focus();
    input.value = args[1];
    input.dispatch("input");
  } else throw new Error(`unknown step ${what}`);
  await settle();
}
console.log(JSON.stringify(snaps));
process.exit(0);
