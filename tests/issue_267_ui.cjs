"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const { CaptionRecovery } = require("../web/caption-recovery.js");

test("CaptionRecovery reset clears cursor and captions, and translated caption replaces untranslated fallback", () => {
  const recovery = new CaptionRecovery();
  assert.deepEqual(
    recovery.accept({ seq: 1, lang: "en", text: "こんにちは", ja: "こんにちは", untranslated: true }, "en"),
    { kind: "insert", index: 0 },
  );
  assert.equal(recovery.lastSeq, 1);
  // Duplicate untranslated fallback is ignored
  assert.equal(
    recovery.accept({ seq: 1, lang: "en", text: "こんにちは", ja: "こんにちは", untranslated: true }, "en"),
    null,
  );
  // Real translation replaces untranslated fallback for the same seq+lang
  assert.deepEqual(
    recovery.accept({ seq: 1, lang: "en", text: "Hello", ja: "こんにちは", untranslated: false }, "en"),
    { kind: "replace", index: 0 },
  );
  assert.equal(recovery.captions[0].text, "Hello");
  assert.equal(recovery.captions[0].untranslated, false);

  recovery.reset();
  assert.equal(recovery.lastSeq, 0);
  assert.deepEqual(recovery.captions, []);
});

test("student.js renders untranslated fallback tag, toggles inference_status banner, and resets cards on lesson_id change", async () => {
  const root = path.join(__dirname, "..");
  const i18nSrc = fs.readFileSync(path.join(root, "web/i18n.js"), "utf8");
  const recoverySrc = fs.readFileSync(path.join(root, "web/caption-recovery.js"), "utf8");
  const studentSrc = fs.readFileSync(path.join(root, "web/student.js"), "utf8");

  class FakeEl {
    constructor(tag = "div") {
      this.tagName = tag.toUpperCase();
      this.className = "";
      this.textContent = "";
      this.value = "";
      this.hidden = false;
      this.disabled = false;
      this.checked = false;
      this.dataset = {};
      this.children = [];
      this.children.item = (i) => this.children[i] || null;
      this.parentNode = null;
      this.scrollTop = 0;
      this.scrollHeight = 0;
      this.clientHeight = 100;
      this._listeners = new Map();
      this.classList = {
        _set: new Set(),
        toggle(cls, force) {
          if (force === undefined) {
            if (this._set.has(cls)) this._set.delete(cls);
            else this._set.add(cls);
          } else if (force) this._set.add(cls);
          else this._set.delete(cls);
        },
        contains(cls) { return this._set.has(cls); },
        add(cls) { this._set.add(cls); },
        remove(cls) { this._set.delete(cls); },
      };
    }
    addEventListener(name, fn) {
      this._listeners.set(name, [...(this._listeners.get(name) || []), fn]);
    }
    append(...nodes) {
      for (const n of nodes) {
        n.parentNode = this;
        this.children.push(n);
      }
    }
    insertBefore(node, ref) {
      node.parentNode = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, node);
      else this.children.push(node);
    }
    replaceChildren() {
      this.children.length = 0;
    }
    after(node) {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      node.parentNode = this.parentNode;
      this.parentNode.children.splice(idx + 1, 0, node);
    }
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    }
    querySelector(sel) {
      const cls = sel.startsWith(".") ? sel.slice(1) : sel;
      return this.children.find((c) => c.className.split(" ").includes(cls)) || null;
    }
    querySelectorAll() { return []; }
    getBoundingClientRect() { return { top: 0 }; }
    setAttribute() {}
  }

  const elements = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) elements.set(id, new FakeEl());
    return elements.get(id);
  };
  getEl("inference-banner").hidden = true;

  const sockets = [];
  class FakeWS {
    static OPEN = 1;
    constructor() {
      this.readyState = FakeWS.OPEN;
      this._listeners = new Map();
      sockets.push(this);
    }
    addEventListener(name, fn) {
      this._listeners.set(name, [...(this._listeners.get(name) || []), fn]);
    }
    send(payload) { this.sent = [...(this.sent || []), JSON.parse(payload)]; }
    close() {}
    emit(name, ev) {
      for (const fn of this._listeners.get(name) || []) fn(ev);
    }
  }

  const sandbox = {
    document: {
      body: new FakeEl("body"),
      documentElement: { lang: "ja" },
      getElementById: getEl,
      createElement: (tag) => new FakeEl(tag),
      querySelectorAll: () => [],
    },
    window: { addEventListener() {} },
    location: { protocol: "http:", host: "127.0.0.1", search: "" },
    localStorage: { getItem: () => null, setItem() {} },
    WebSocket: FakeWS,
    fetch: async () => ({ ok: true, json: async () => ({ languages: [{ code: "en", label: "English" }] }) }),
    setTimeout() {},
    Date,
    Option: function(t, v) { return new FakeEl("option"); },
  };
  vm.createContext(sandbox);
  vm.runInContext(i18nSrc, sandbox);
  vm.runInContext(recoverySrc, sandbox);
  vm.runInContext(studentSrc.replace(/init\(\);\s*$/, ""), sandbox);
  vm.runInContext('state.lang = "en"; state.code = "1234";', sandbox);

  // Joined with repreparing + lesson-1
  vm.runInContext(
    'handleMessage({ type: "joined", seq_head: 0, history_from: 1, languages: [], session_state: "live", recording: false, speaking: false, inference_state: "repreparing", lesson_id: "lesson-1" })',
    sandbox,
  );
  assert.equal(getEl("inference-banner").hidden, false);

  // Inference ready hides banner
  vm.runInContext('handleMessage({ type: "inference_status", state: "ready" })', sandbox);
  assert.equal(getEl("inference-banner").hidden, true);

  // Untranslated fallback caption renders Japanese text + untranslated badge
  vm.runInContext(
    'handleMessage({ type: "caption", seq: 1, ja: "テスト", text: "テスト", lang: "en", delay_ms: 100, untranslated: true })',
    sandbox,
  );
  assert.equal(getEl("cards").children.length, 1);
  assert.ok(getEl("cards").children[0].querySelector(".untranslated-tag"));

  // Real translation replaces card and removes untranslated badge
  vm.runInContext(
    'handleMessage({ type: "caption", seq: 1, ja: "テスト", text: "Test", lang: "en", delay_ms: 120, untranslated: false })',
    sandbox,
  );
  assert.equal(getEl("cards").children.length, 1);
  assert.equal(getEl("cards").children[0].querySelector(".text").textContent, "Test");
  assert.equal(getEl("cards").children[0].querySelector(".untranslated-tag"), null);

  // Reconnect includes last_seq and lesson_id so server detects cross-period reconnects
  vm.runInContext("state.ws = null; connect(state.captionRecovery.lastSeq);", sandbox);
  sockets.at(-1).emit("open", {});
  assert.deepEqual(sockets.at(-1).sent[0], {
    type: "join", role: "student", code: "1234", lang: "en", last_seq: 1, lesson_id: "lesson-1",
  });

  // Lesson ID rotation clears previous period cards & resets lastSeq
  vm.runInContext('handleMessage({ type: "session", state: "live", lesson_id: "lesson-2" })', sandbox);
  assert.equal(getEl("cards").children.length, 0);
  assert.equal(vm.runInContext("state.captionRecovery.lastSeq", sandbox), 0);
});
