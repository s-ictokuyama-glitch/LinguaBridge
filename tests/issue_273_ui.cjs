"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const ROOT = path.join(__dirname, "..");
const I18N_SRC = fs.readFileSync(path.join(ROOT, "web/i18n.js"), "utf8");
const RECOVERY_SRC = fs.readFileSync(path.join(ROOT, "web/caption-recovery.js"), "utf8");
const STUDENT_SRC = fs.readFileSync(path.join(ROOT, "web/student.js"), "utf8");
const TEACHER_SRC = fs.readFileSync(path.join(ROOT, "web/teacher.js"), "utf8");

function makeStudentHarness({ search = "", savedStorage = {} } = {}) {
  class FakeClassList {
    constructor(el) {
      this._el = el;
      this._set = new Set();
    }
    toggle(cls, force) {
      if (force === undefined) {
        if (this._set.has(cls)) this._set.delete(cls);
        else this._set.add(cls);
      } else if (force) this._set.add(cls);
      else this._set.delete(cls);
      this._el._className = [...this._set].join(" ");
    }
    contains(cls) { return this._set.has(cls); }
    add(cls) { this._set.add(cls); this._el._className = [...this._set].join(" "); }
    remove(cls) { this._set.delete(cls); this._el._className = [...this._set].join(" "); }
  }

  let activeElement = null;

  class FakeEl {
    constructor(tag = "div") {
      this.tagName = tag.toUpperCase();
      this._className = "";
      this.classList = new FakeClassList(this);
      this.textContent = "";
      this.value = "";
      this.hidden = false;
      this.disabled = false;
      this.checked = false;
      this.lang = "";
      this.dataset = {};
      this.attrs = {};
      this.children = [];
      this.children.item = (i) => this.children[i] || null;
      this.parentNode = null;
      this.scrollTop = 0;
      this.scrollHeight = 0;
      this.clientHeight = 200;
      this._listeners = new Map();
    }
    get className() { return this._className; }
    set className(val) {
      this._className = String(val || "");
      this.classList._set = new Set(this._className.split(/\s+/).filter(Boolean));
    }
    addEventListener(name, fn) {
      this._listeners.set(name, [...(this._listeners.get(name) || []), fn]);
    }
    dispatch(name, ev = {}) {
      for (const fn of this._listeners.get(name) || []) fn(ev);
    }
    append(...nodes) {
      for (const n of nodes) {
        n.parentNode = this;
        this.children.push(n);
      }
    }
    appendChild(n) {
      this.append(n);
      return n;
    }
    insertBefore(node, ref) {
      const idx = ref ? this.children.indexOf(ref) : -1;
      node.parentNode = this;
      if (idx >= 0) this.children.splice(idx, 0, node);
      else this.children.push(node);
    }
    replaceChildren() { this.children.length = 0; }
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    getAttribute(k) { return this.attrs[k] ?? null; }
    removeAttribute(k) { delete this.attrs[k]; }
    focus() { activeElement = this; }
    contains(target) {
      if (target === this) return true;
      return this.children.some((c) => c.contains(target));
    }
    querySelector(sel) {
      const cls = sel.startsWith(".") ? sel.slice(1) : sel;
      return this.children.find((c) => c.className.split(" ").includes(cls)) || null;
    }
    querySelectorAll() {
      const out = [];
      const walk = (node) => {
        for (const c of node.children) {
          if (["BUTTON", "INPUT", "SELECT", "TEXTAREA", "A"].includes(c.tagName)) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    }
  }

  const elements = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) elements.set(id, new FakeEl());
    return elements.get(id);
  };
  const codeCells = [new FakeEl("span"), new FakeEl("span"), new FakeEl("span"), new FakeEl("span")];
  getEl("settings-sheet").hidden = true;
  getEl("settings-backdrop").hidden = true;
  getEl("caption-screen").hidden = true;
  getEl("join-btn").disabled = true;

  const settingsClose = getEl("settings-close");
  settingsClose.tagName = "BUTTON";
  const jaToggle = getEl("ja-toggle");
  jaToggle.tagName = "INPUT";
  const langSelect = getEl("lang-select");
  langSelect.tagName = "SELECT";
  getEl("settings-sheet").append(settingsClose, jaToggle, langSelect);

  for (const sz of ["s", "m", "l"]) {
    const b = new FakeEl("button");
    b.dataset.size = sz;
    getEl("size-buttons").append(b);
  }
  for (const th of ["system", "light", "dark"]) {
    const b = new FakeEl("button");
    b.dataset.themeValue = th;
    getEl("theme-buttons").append(b);
  }

  const i18nNodes = [];
  const leadNode = new FakeEl("p");
  leadNode.dataset.i18n = "join_lead";
  leadNode.textContent = "日本語 / English / 中文";
  i18nNodes.push(leadNode);

  const storage = new Map(Object.entries(savedStorage));
  const replaceStateCalls = [];
  const sockets = [];
  const docListeners = new Map();

  class FakeWS {
    static OPEN = 1;
    constructor(url) {
      this.url = url;
      this.readyState = FakeWS.OPEN;
      this._listeners = new Map();
      this.sent = [];
      sockets.push(this);
    }
    addEventListener(name, fn) {
      this._listeners.set(name, [...(this._listeners.get(name) || []), fn]);
    }
    send(payload) { this.sent.push(JSON.parse(payload)); }
    close() {}
  }

  const docElem = {
    lang: "ja",
    dataset: {},
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
  };

  const sandbox = {
    URLSearchParams,
    document: {
      documentElement: docElem,
      hidden: false,
      get activeElement() { return activeElement; },
      getElementById: getEl,
      createElement: (tag) => new FakeEl(tag),
      querySelectorAll: (sel) => {
        if (sel === ".code-cells span") return codeCells;
        if (sel === "[data-i18n]") return i18nNodes;
        return [];
      },
      addEventListener(name, fn) {
        docListeners.set(name, [...(docListeners.get(name) || []), fn]);
      },
    },
    window: { addEventListener() {} },
    location: { protocol: "http:", host: "127.0.0.1:8000", pathname: "/", search, hash: "" },
    history: {
      replaceState(_state, _title, url) { replaceStateCalls.push(url); },
    },
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
    },
    WebSocket: FakeWS,
    fetch: async () => ({
      ok: true,
      json: async () => ({
        languages: [
          { code: "en", label: "English" },
          { code: "zh", label: "中文（简体）" },
        ],
      }),
    }),
    setTimeout() { return 1; },
    clearTimeout() {},
    Date,
  };

  vm.createContext(sandbox);
  vm.runInContext(I18N_SRC, sandbox);
  vm.runInContext(RECOVERY_SRC, sandbox);
  vm.runInContext(STUDENT_SRC.replace(/init\(\);\s*$/, ""), sandbox);

  return {
    sandbox,
    getEl,
    codeCells,
    leadNode,
    storage,
    replaceStateCalls,
    sockets,
    docElem,
    get activeElement() { return activeElement; },
    emitDocKey(ev) {
      for (const fn of docListeners.get("keydown") || []) fn(ev);
    },
  };
}

test("student.js keeps multilingual copy before lang selection, strips ?code=, normalizes full-width digits, submits form, and persists lb_lang", async () => {
  const h = makeStudentHarness({ search: "?code=%EF%BC%94%EF%BC%98%EF%BC%93%EF%BC%91&ref=qr" });
  await h.sandbox.init();

  // ?code= normalized and stripped while preserving other query params
  assert.equal(h.getEl("code-input").value, "4831");
  assert.deepEqual(h.codeCells.map((c) => c.textContent), ["4", "8", "3", "1"]);
  assert.deepEqual(h.replaceStateCalls, ["/?ref=qr"]);

  // Before selecting language, multilingual copy is preserved
  assert.equal(h.leadNode.textContent, "日本語 / English / 中文");
  assert.equal(h.getEl("join-btn").disabled, true);

  // Full-width digit input & paste normalization
  h.getEl("code-input").value = " ９０-１２ ";
  h.getEl("code-input").dispatch("input");
  assert.equal(h.getEl("code-input").value, "9012");

  let pastePrevented = false;
  h.getEl("code-input").dispatch("paste", {
    clipboardData: { getData: () => "　４８３１　" },
    preventDefault() { pastePrevented = true; },
  });
  assert.equal(pastePrevented, true);
  assert.equal(h.getEl("code-input").value, "4831");

  // Select English -> persists lb_lang and translates join UI
  const enBtn = h.getEl("lang-options").children[0];
  enBtn.dispatch("click");
  assert.equal(h.storage.get("lb_lang"), "en");
  assert.equal(h.docElem.lang, "en");
  assert.match(h.leadNode.textContent, /What the teacher says/);
  assert.equal(h.getEl("join-btn").disabled, false);

  // Form submit (Enter key) prevents default reload and connects WS
  let submitPrevented = false;
  h.getEl("join-form").dispatch("submit", { preventDefault() { submitPrevented = true; } });
  assert.equal(submitPrevented, true);
  assert.equal(h.sockets.length, 1);

  // Restoring saved lb_lang on reload auto-selects language
  const h2 = makeStudentHarness({ savedStorage: { lb_lang: "zh", lb_theme: "dark" } });
  await h2.sandbox.init();
  assert.equal(h2.docElem.lang, "zh");
  assert.equal(h2.docElem.attrs["data-theme"], "dark");
});

test("student.js sets lang='ja' on .ja, toggles theme, and traps Tab/Shift+Tab/Escape in settings sheet", async () => {
  const h = makeStudentHarness({ savedStorage: { lb_lang: "en" } });
  await h.sandbox.init();

  const card = h.sandbox.createCaptionCard({
    seq: 1,
    ja: "こんにちは",
    text: "Hello",
    lang: "en",
    delay_ms: 50,
  });
  const jaEl = card.querySelector(".ja");
  assert.equal(jaEl.lang, "ja");

  // Manual theme toggle
  const darkBtn = h.getEl("theme-buttons").children[2];
  darkBtn.dispatch("click");
  assert.equal(h.docElem.attrs["data-theme"], "dark");
  assert.equal(h.storage.get("lb_theme"), "dark");
  assert.equal(darkBtn.attrs["aria-pressed"], "true");

  const systemBtn = h.getEl("theme-buttons").children[0];
  systemBtn.dispatch("click");
  assert.equal(h.docElem.attrs["data-theme"], undefined);
  assert.equal(h.storage.get("lb_theme"), "system");

  // Settings dialog focus trap & aria-expanded
  h.getEl("settings-btn").dispatch("click");
  assert.equal(h.getEl("settings-sheet").hidden, false);
  assert.equal(h.getEl("settings-btn").attrs["aria-expanded"], "true");
  assert.equal(h.activeElement, h.getEl("settings-close"));

  // Shift+Tab on first focusable wraps to last (lang-select)
  let prevented = false;
  h.emitDocKey({ key: "Tab", shiftKey: true, preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(h.activeElement, h.getEl("lang-select"));

  // Tab on last focusable wraps to first (settings-close)
  prevented = false;
  h.emitDocKey({ key: "Tab", shiftKey: false, preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(h.activeElement, h.getEl("settings-close"));

  // Escape closes and restores focus to settings-btn
  h.emitDocKey({ key: "Escape", preventDefault() {} });
  assert.equal(h.getEl("settings-sheet").hidden, true);
  assert.equal(h.getEl("settings-btn").attrs["aria-expanded"], "false");
  assert.equal(h.activeElement, h.getEl("settings-btn"));
});

test("teacher.js handles remote /api/teacher-info without join code, shows cert_warning, and renders join info from WS joined", async () => {
  const elements = new Map();
  const sockets = [];
  const replies = [
    {
      status: 200,
      body: {
        teacher_url: "https://192.168.5.25:8443/teacher",
        tls: {},
        languages: [{ code: "en", label: "English" }],
        cert_warning: "証明書の有効期限が近づいています（残り10日）。",
      },
    },
    {
      status: 200,
      body: {
        teacher_url: "https://192.168.5.25:8443/teacher",
        tls: {},
        languages: [{ code: "en", label: "English" }],
        cert_warning: null,
      },
    },
  ];
  const sandbox = {
    document: {
      body: { dataset: {} },
      getElementById(id) {
        if (!elements.has(id)) {
          elements.set(id, Object.assign(new EventTarget(), {
            textContent: "",
            hidden: true,
            value: "",
            disabled: false,
            classList: { remove() {}, toggle() {} },
          }));
        }
        return elements.get(id);
      },
    },
    location: { protocol: "https:", host: "192.168.5.25:8443" },
    navigator: {},
    setTimeout() {},
    WebSocket: class extends EventTarget {
      constructor() { super(); sockets.push(this); }
      send() {}
      emit(msg) { this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify(msg) })); }
      close() {}
    },
    fetch: async () => {
      const reply = replies.shift();
      return { ok: reply.status === 200, status: reply.status, json: async () => reply.body };
    },
    AbortSignal,
    QRCode: function (el, opts) { el.textContent = opts.text; },
  };
  vm.createContext(sandbox);
  vm.runInContext(TEACHER_SRC.replace(/init\(\);\s*$/, ""), sandbox);

  await sandbox.init();
  assert.equal(elements.get("teacher-join-form").hidden, false);
  assert.equal(elements.get("cert-warning").hidden, false);
  assert.match(elements.get("cert-warning").textContent, /残り10日/);
  assert.equal(elements.get("qr").textContent, "");

  // Authenticate as remote teacher -> receives join_code & join_url in Joined
  elements.get("teacher-code").value = "604831";
  elements.get("teacher-join-form").dispatchEvent(new Event("submit", { cancelable: true }));
  const ws = sockets[0];
  ws.dispatchEvent(new Event("open"));
  ws.emit({
    type: "joined",
    session_state: "idle",
    languages: [{ code: "en", label: "English" }],
    join_code: "4831",
    join_url: "http://192.168.5.25:8000/?code=4831",
  });
  assert.equal(elements.get("teacher-join-form").hidden, true);
  assert.equal(elements.get("join-code").textContent, "4831");
  assert.equal(elements.get("join-code-live").textContent, "4831");
  assert.equal(elements.get("join-url").textContent, "http://192.168.5.25:8000/?code=4831");
  assert.equal(elements.get("qr").textContent, "http://192.168.5.25:8000/?code=4831");

  // Subsequent monitorJoinInfo poll without code/join_url preserves authenticated join info & clears warning
  await sandbox.refreshJoinInfo();
  assert.equal(elements.get("join-code").textContent, "4831");
  assert.equal(elements.get("qr").textContent, "http://192.168.5.25:8000/?code=4831");
  assert.equal(elements.get("cert-warning").hidden, true);
});
