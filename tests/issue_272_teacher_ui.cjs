"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const TEACHER_JS = fs.readFileSync(
  path.join(__dirname, "..", "web", "teacher.js"),
  "utf8",
);

class FakeClassList {
  constructor() {
    this._set = new Set();
  }
  add(...names) {
    for (const n of names) this._set.add(n);
  }
  remove(...names) {
    for (const n of names) this._set.delete(n);
  }
  toggle(name, force) {
    if (force === undefined) {
      if (this._set.has(name)) {
        this._set.delete(name);
        return false;
      }
      this._set.add(name);
      return true;
    }
    if (force) this._set.add(name);
    else this._set.delete(name);
    return Boolean(force);
  }
  contains(name) {
    return this._set.has(name);
  }
}

class FakeElement {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.textContent = "";
    this.disabled = false;
    this.hidden = false;
    this.checked = false;
    this.value = "";
    this.className = "";
    this.lang = "";
    this.children = [];
    this.style = {};
    this.dataset = {};
    this.attrs = {};
    this.classList = new FakeClassList();
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 200;
    this._listeners = new Map();
  }
  get firstChild() {
    return this.children[0] || null;
  }
  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    this.scrollHeight += 30;
    return child;
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }
  replaceChildren(...nodes) {
    this.children = [];
    for (const n of nodes) this.appendChild(n);
  }
  setAttribute(name, val) {
    this.attrs[name] = String(val);
  }
  getAttribute(name) {
    return this.attrs[name] ?? null;
  }
  addEventListener(type, fn, opts) {
    this._listeners.set(type, [...(this._listeners.get(type) || []), { fn, opts }]);
  }
  async emit(type, ev = {}) {
    for (const { fn } of this._listeners.get(type) || []) {
      await fn(ev);
    }
  }
}

function createHarness({ withAbortSignalTimeout = true } = {}) {
  const elements = new Map();
  const docListeners = new Map();
  const sockets = [];
  const fetchCalls = [];
  const clearedTimers = [];
  let nextTimerId = 1;
  const activeTimers = new Map();

  const getEl = (id) => {
    if (!elements.has(id)) elements.set(id, new FakeElement());
    return elements.get(id);
  };
  for (const id of [
    "page-error", "network-error", "local-teacher-code-panel", "local-teacher-code",
    "toggle-local-teacher-code", "teacher-join-form", "teacher-code", "teacher-join-btn",
    "teacher-join-error", "qr", "join-code", "join-code-live", "join-url", "session-state",
    "start-btn", "pause-btn", "end-btn", "end-confirm-group", "end-confirm-btn",
    "end-cancel-btn", "mic-status", "mic-select", "mic-preset", "mic-notice",
    "record-toggle", "record-indicator", "mic-meter-bar", "silence-warning",
    "overload-warning", "recording-warning", "inference-warning", "translation-preview",
    "translation-preview-list", "stat-students", "stat-langs", "stat-delay", "delay-cell",
    "stat-asr-wait", "stat-asr-active", "stat-asr-ms", "stat-mt-queue", "stat-mt-ms",
    "stat-cache", "transcript", "partial",
  ]) {
    const el = getEl(id);
    if (
      id.endsWith("-warning") || id === "mic-notice" || id === "end-confirm-group" ||
      id === "partial" || id === "page-error" || id === "network-error"
    ) {
      el.hidden = true;
    }
  }

  class FakeWS {
    static OPEN = 1;
    static CLOSED = 3;
    constructor(url) {
      this.url = url;
      this.readyState = FakeWS.OPEN;
      this._listeners = new Map();
      this.sent = [];
      sockets.push(this);
    }
    addEventListener(type, fn) {
      this._listeners.set(type, [...(this._listeners.get(type) || []), fn]);
    }
    send(data) {
      if (typeof data === "string") this.sent.push(JSON.parse(data));
    }
    close() {
      this.readyState = FakeWS.CLOSED;
    }
    emit(type, ev = {}) {
      for (const fn of this._listeners.get(type) || []) fn(ev);
    }
  }

  class FakeAbortController {
    constructor() {
      this.aborted = false;
      this.signal = { aborted: false, source: "controller" };
    }
    abort() {
      this.aborted = true;
      this.signal.aborted = true;
    }
  }

  const sandbox = {
    document: {
      body: { dataset: {} },
      hidden: false,
      createElement: (tag) => new FakeElement(tag),
      getElementById: getEl,
      addEventListener(type, fn) {
        docListeners.set(type, [...(docListeners.get(type) || []), fn]);
      },
    },
    window: {
      AudioContext: class {
        constructor() {
          this.state = "running";
          this.audioWorklet = { addModule: async () => {} };
        }
        async resume() { this.state = "running"; }
        async close() { this.state = "closed"; }
        createGain() { return { gain: { value: 1 }, connect() {} }; }
        createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
      },
    },
    AudioWorkletNode: class {
      constructor() { this.port = { postMessage() {}, close() {} }; }
      connect() {}
      disconnect() {}
    },
    navigator: {
      mediaDevices: {
        async getUserMedia() {
          const track = { readyState: "live", stop() { this.readyState = "ended"; } };
          return { getTracks: () => [track], getAudioTracks: () => [track] };
        },
        enumerateDevices: async () => [],
        addEventListener() {},
      },
    },
    WebSocket: FakeWS,
    AbortController: FakeAbortController,
    AbortSignal: withAbortSignalTimeout ? { timeout: (ms) => ({ timeoutMs: ms }) } : {},
    localStorage: { getItem: () => null, setItem() {} },
    location: { protocol: "http:", host: "127.0.0.1:8000" },
    fetch: async (url, opts) => {
      fetchCalls.push({ url, opts });
      return {
        ok: true,
        status: 200,
        json: async () => ({
          code: "4831",
          join_url: "http://127.0.0.1:8000/?code=4831",
          teacher_code: "604831",
        }),
      };
    },
    setTimeout(fn, delay) {
      const id = nextTimerId++;
      activeTimers.set(id, { fn, delay });
      return id;
    },
    clearTimeout(id) {
      if (activeTimers.delete(id)) clearedTimers.push(id);
    },
    Option: function (text, value) { return { text, value }; },
    QRCode: function () {},
    Int16Array,
    Math,
  };

  vm.createContext(sandbox);
  vm.runInContext(TEACHER_JS.replace(/init\(\);\s*$/, ""), sandbox);

  return {
    sandbox,
    getEl,
    sockets,
    fetchCalls,
    clearedTimers,
    emitDoc(type, ev = {}) {
      for (const fn of docListeners.get(type) || []) fn(ev);
    },
    sendMsg(payload) {
      sockets.at(-1).emit("message", { data: JSON.stringify(payload) });
    },
  };
}

test("inline 2-step end confirmation prevents accidental 1-click end during live and paused", async () => {
  const h = createHarness();
  await h.sandbox.init();
  const ws = h.sockets[0];
  ws.emit("open");
  h.sendMsg({
    type: "joined",
    session_state: "live",
    recording: false,
    lesson_id: "L1",
    languages: [{ code: "en", label: "English" }, { code: "zh", label: "中文" }],
  });

  // 1st click opens inline confirmation without sending end
  await h.getEl("end-btn").emit("click");
  assert.equal(h.getEl("end-confirm-group").hidden, false);
  assert.equal(h.getEl("end-btn").getAttribute("aria-expanded"), "true");
  assert.deepEqual(ws.sent.filter((m) => m.type === "control"), []);

  // Cancel via Escape hides confirmation without sending end
  h.emitDoc("keydown", { key: "Escape" });
  assert.equal(h.getEl("end-confirm-group").hidden, true);
  assert.deepEqual(ws.sent.filter((m) => m.type === "control"), []);

  // Re-open in paused state and cancel via #start-btn ("再開") -> confirmation must close
  h.sendMsg({ type: "session", state: "paused", lesson_id: "L1" });
  await h.getEl("end-btn").emit("click");
  assert.equal(h.getEl("end-confirm-group").hidden, false);
  await h.getEl("start-btn").emit("click");
  assert.equal(h.getEl("end-confirm-group").hidden, true);
  assert.equal(h.getEl("end-btn").getAttribute("aria-expanded"), "false");

  // Re-open in paused state and cancel via cancel button
  await h.getEl("end-btn").emit("click");
  assert.equal(h.getEl("end-confirm-group").hidden, false);
  await h.getEl("end-cancel-btn").emit("click");
  assert.equal(h.getEl("end-confirm-group").hidden, true);

  // Confirm actually sends control: end
  await h.getEl("end-btn").emit("click");
  await h.getEl("end-confirm-btn").emit("click");
  assert.equal(h.getEl("end-confirm-group").hidden, true);
  assert.deepEqual(ws.sent.filter((m) => m.type === "control"), [
    { type: "control", action: "start" },
    { type: "control", action: "end" },
  ]);
});

test("collapsible translation preview shows latest 2 items per active language and clears on new lesson", async () => {
  const h = createHarness();
  await h.sandbox.init();
  h.sockets[0].emit("open");
  h.sendMsg({
    type: "joined",
    session_state: "live",
    recording: false,
    lesson_id: "L1",
    languages: [{ code: "en", label: "English" }, { code: "zh", label: "中文" }],
  });

  h.sendMsg({ type: "stats", students: 2, langs: { en: 1, zh: 1 }, queue_depth: 0, median_delay_ms: 100 });
  h.sendMsg({ type: "translation_preview", seq: 1, lang: "en", text: "One", untranslated: false });
  h.sendMsg({ type: "translation_preview", seq: 2, lang: "en", text: "Two", untranslated: false });
  h.sendMsg({ type: "translation_preview", seq: 3, lang: "en", text: "Three", untranslated: false });
  h.sendMsg({ type: "translation_preview", seq: 3, lang: "zh", text: "三", untranslated: true });

  const list = h.getEl("translation-preview-list");
  assert.equal(list.children.length, 2);
  const enBox = list.children.find((c) => c.dataset.lang === "en");
  const enItems = enBox.children[1].children.map((li) => li.textContent);
  assert.deepEqual(enItems, ["#2 Two", "#3 Three"]);
  const zhBox = list.children.find((c) => c.dataset.lang === "zh");
  assert.equal(zhBox.children[1].children[0].className, "preview-item untranslated");
  assert.equal(zhBox.children[1].children[0].lang, "ja");

  // When zh students leave, only active en language remains shown
  h.sendMsg({ type: "stats", students: 1, langs: { en: 1 }, queue_depth: 0, median_delay_ms: 100 });
  assert.equal(list.children.length, 1);
  assert.equal(list.children[0].dataset.lang, "en");

  // New lesson resets previews
  h.sendMsg({ type: "session", state: "live", lesson_id: "L2" });
  assert.equal(list.children.length, 1);
  assert.equal(list.children[0].className, "preview-empty");
});

test("recording warning, inference warning, and mic notice stay independent from mic-status updates", async () => {
  const h = createHarness();
  await h.sandbox.init();
  h.sockets[0].emit("open");
  h.sendMsg({ type: "joined", session_state: "ended", recording: true, lesson_id: "L1" });

  h.sendMsg({ type: "error", code: "recording_save_failed", message: "ディスク容量不足" });
  h.sendMsg({ type: "inference_status", state: "repreparing" });
  h.sendMsg({ type: "error", code: "recording_pending", message: "別の通知" });

  assert.equal(h.getEl("recording-warning").hidden, false);
  assert.match(h.getEl("recording-warning").textContent, /ディスク容量不足/);
  assert.equal(h.getEl("inference-warning").hidden, false);
  assert.match(h.getEl("mic-status").textContent, /別の通知/);
});

test("transcript pauses auto-scroll when scrolled up and mic meter uses GPU transform scaleX", async () => {
  const h = createHarness();
  await h.sandbox.init();
  h.sockets[0].emit("open");
  h.sendMsg({ type: "joined", session_state: "live", recording: false, lesson_id: "L1" });

  const transcript = h.getEl("transcript");
  for (let i = 1; i <= 10; i++) {
    h.sendMsg({ type: "asr_final", seq: i, ja: `発話${i}`, asr_ms: 20, turn_id: i });
  }
  assert.equal(transcript.scrollTop, transcript.scrollHeight);

  // Scroll up to read older lines -> incoming asr_final must NOT yank scrollTop back to bottom
  transcript.scrollTop = 10;
  await transcript.emit("scroll");
  h.sendMsg({ type: "asr_final", seq: 11, ja: "発話11", asr_ms: 20, turn_id: 11 });
  assert.equal(transcript.scrollTop, 10);

  // Scroll back near bottom -> resumes auto-follow
  transcript.scrollTop = transcript.scrollHeight - transcript.clientHeight;
  await transcript.emit("scroll");
  h.sendMsg({ type: "asr_final", seq: 12, ja: "発話12", asr_ms: 20, turn_id: 12 });
  assert.equal(transcript.scrollTop, transcript.scrollHeight);

  // Mic meter updates transform: scaleX(...) instead of width
  const pcm = new Int16Array(160);
  pcm.fill(1500);
  h.sandbox.updateMicMeter(pcm.buffer);
  assert.equal(h.getEl("mic-meter-bar").style.transform, "scaleX(0.500)");
  assert.equal(h.getEl("mic-meter-bar").style.width, undefined);
});

test("Safari 15 fallback uses AbortController and works without Object.hasOwn or AbortSignal.timeout", async () => {
  const h = createHarness({ withAbortSignalTimeout: false });
  const savedHasOwn = Object.hasOwn;
  Object.hasOwn = undefined;
  try {
    await h.sandbox.init();
  } finally {
    Object.hasOwn = savedHasOwn;
  }
  assert.equal(h.fetchCalls.length, 1);
  assert.equal(h.fetchCalls[0].opts.signal.source, "controller");
  assert.ok(h.clearedTimers.length >= 1);
});
