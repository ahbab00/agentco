// Runs agentco/ui/static/app.js against a tiny DOM stub and reports what it did. Used by pytest.
const fs = require("fs");
const vm = require("vm");

const src = fs.readFileSync(process.argv[2], "utf8");
const listeners = {};
const registry = {};
const replaced = [];
let now = 1000000;

class El {
  constructor(tag) { this.tag = tag; this.attrs = {}; this.kids = []; this.id = ""; this.className = "";
                     this.textContent = ""; this.href = ""; }
  getAttribute(n) { return Object.prototype.hasOwnProperty.call(this.attrs, n) ? this.attrs[n] : null; }
  setAttribute(n, v) { this.attrs[n] = String(v); }
  appendChild(c) { this.kids.push(c); return c; }
  replaceWith(n) { replaced.push({ old: this, node: n }); delete registry[this.id]; if (n.id) registry[n.id] = n; }
  text() { return [this.textContent].concat(this.kids.map((k) => (k.text ? k.text() : k.data || ""))).join(" "); }
}
const document = {
  addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
  createElement(t) { return new El(t); },
  createTextNode(t) { return { data: t }; },
  getElementById(id) { return registry[id] || null; },
};
const ctx = { document, window: { location: { pathname: "/replies", search: "?x=1" } },
              Date: { now: () => now }, Object, parseInt, console };
vm.createContext(ctx);
vm.runInContext(src, ctx);

function poller(id, kind, max) {
  const el = new El("article");
  el.id = id; el.attrs["data-poll"] = kind; el.attrs["data-max"] = String(max);
  registry[id] = el;
  return el;
}
function fire(name, detail) {
  const ev = { detail, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } };
  (listeners[name] || []).forEach((fn) => fn(ev));
  return ev;
}
const out = {};

// 1. a failing poll (403 after a restart, lost connection, timeout) replaces the element
for (const name of ["htmx:responseError", "htmx:sendError", "htmx:timeout"]) {
  const el = poller("card-a-" + name, "send", 180);
  fire(name, { elt: el });
  const r = replaced.pop();
  out[name] = { replaced: !!r, role: r && r.node.attrs.role, id: r && r.node.id, text: r && r.node.text(),
                link: r && r.node.kids.some((k) => k.href === "/replies?x=1") };
}

// 2. a poll inside the allowed time goes ahead; after data-max it is cancelled with a visible message
const el2 = poller("card-b", "send", 100);
now = 5000000;
const first = fire("htmx:beforeRequest", { elt: el2 });
out.first = { prevented: first.defaultPrevented, replaced: replaced.length };
now += 99000;
const within = fire("htmx:beforeRequest", { elt: el2 });
out.within = { prevented: within.defaultPrevented, replaced: replaced.length };
now += 2000;
const late = fire("htmx:beforeRequest", { elt: el2 });
const r2 = replaced.pop();
out.late = { prevented: late.defaultPrevented, replaced: !!r2, text: r2 && r2.node.text(), id: r2 && r2.node.id };

// 3. elements that are not polling are ignored
const plain = new El("div"); plain.id = "x";
fire("htmx:responseError", { elt: plain });
fire("htmx:beforeRequest", { elt: plain });
out.ignored = { replaced: replaced.length };

// 4. the clock restarts once a terminal state removed data-poll
const el3 = poller("card-c", "send", 10);
now = 9000000; fire("htmx:beforeRequest", { elt: el3 });
registry["card-c"] = new El("article"); registry["card-c"].id = "card-c";   // swapped-in terminal result: no data-poll
fire("htmx:afterSettle", {});
const el3b = poller("card-c", "send", 10);
now += 60000;
const restart = fire("htmx:beforeRequest", { elt: el3b });
out.restart = { prevented: restart.defaultPrevented };

// 5. a job poll gets job-flavoured wording
const el4 = poller("card-d", "job", 180);
fire("htmx:responseError", { elt: el4 });
out.job = replaced.pop().node.text();

console.log(JSON.stringify(out));
