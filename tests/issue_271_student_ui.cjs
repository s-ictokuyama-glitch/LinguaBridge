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

function makeHarness({ withRaf = true } = {}) {
  class FakeClassList {
    constructor(el) {
      this._el = el;
      this._set = new Set();
    }
    _syncFromString(str) {
      this._set = new Set(String(str || "").split(/\s+/).filter(Boolean));
    }
    _syncToString() {
      this._el._className = [...this._set].join(" ");
    }
    toggle(cls, force) {
      if (force === undefined) {
        if (this._set.has(cls)) this._set.delete(cls);
        else this._set.add(cls);
      } else if (force) this._set.add(cls);
      else this._set.delete(cls);
      this._syncToString();
    }
    contains(cls) { return this._set.has(cls); }
    add(cls) { this._set.add(cls); this._syncToString(); }
    remove(cls) { this._set.delete(cls); this._syncToString(); }
  }

  class FakeFragment {
    constructor() {
      this.isFragment = true;
      this.children = [];
    }
    appendChild(node) {
      this.children.push(node);
      return node;
    }
  }

  let fragmentCount = 0;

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
      this.dataset = {};
      this.children = [];
      this.children.item = (i) => this.children[i] || null;
      this.parentNode = null;
      this.scrollTop = 0;
      this.clientHeight = 200;
      this._listeners = new Map();
      this._listenerOptions = new Map();
    }
    get className() { return this._className; }
    set className(val) {
      this._className = String(val || "");
      this.classList._syncFromString(this._className);
    }
    get scrollHeight() {
      return this.children.length * 40;
    }
    addEventListener(name, fn, opts) {
      this._listeners.set(name, [...(this._listeners.get(name) || []), fn]);
      this._listenerOptions.set(name, [...(this._listenerOptions.get(name) || []), opts]);
    }
    dispatch(name, ev = {}) {
      for (const fn of this._listeners.get(name) || []) fn(ev);
    }
    append(...nodes) {
      for (const n of nodes) {
        if (n.parentNode) n.remove();
        n.parentNode = this;
        this.children.push(n);
      }
    }
    insertBefore(node, ref) {
      const list = node.isFragment ? [...node.children] : [node];
      const idx = ref ? this.children.indexOf(ref) : -1;
      let insertAt = idx >= 0 ? idx : this.children.length;
      for (const n of list) {
        if (n.parentNode) n.remove();
        n.parentNode = this;
        this.children.splice(insertAt, 0, n);
        insertAt += 1;
      }
    }
    replaceChildren() {
      for (const c of this.children) c.parentNode = null;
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
    focus() {}
  }

  const elements = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) elements.set(id, new FakeEl());
    return elements.get(id);
  };
  getEl("inference-banner").hidden = true;
  getEl("join-error").hidden = true;
  getEl("reconnect-btn").hidden = true;
  getEl("caption-screen").hidden = true;
  for (const sz of ["s", "m", "l"]) {
    const b = new FakeEl("button");
    b.dataset.size = sz;
    getEl("size-buttons").append(b);
  }

  const sockets = [];
  class FakeWS {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSED = 3;
    constructor(url) {
      this.url = url;
      this.readyState = FakeWS.CONNECTING;
      this._listeners = new Map();
      this.sent = [];
      sockets.push(this);
    }
    addEventListener(name, fn) {
      this._listeners.set(name, [...(this._listeners.get(name) || []), fn]);
    }
    send(payload) { this.sent.push(JSON.parse(payload)); }
    close() { this.readyState = FakeWS.CLOSED; }
    emit(name, ev = {}) {
      if (name === "open") this.readyState = FakeWS.OPEN;
      if (name === "close") this.readyState = FakeWS.CLOSED;
      for (const fn of this._listeners.get(name) || []) fn(ev);
    }
  }

  let nextTimerId = 1;
  const timers = new Map();
  const clearedTimers = [];
  let nextRafId = 1;
  const rafQueue = new Map();
  let rafFlushCount = 0;

  const docListeners = new Map();
  const winListeners = new Map();

  const sandbox = {
    URLSearchParams,
    document: {
      body: new FakeEl("body"),
      documentElement: { lang: "ja" },
      hidden: false,
      getElementById: getEl,
      createElement: (tag) => new FakeEl(tag),
      createDocumentFragment: () => {
        fragmentCount += 1;
        return new FakeFragment();
      },
      querySelectorAll: () => [],
      addEventListener(name, fn) {
        docListeners.set(name, [...(docListeners.get(name) || []), fn]);
      },
    },
    window: {
      addEventListener(name, fn) {
        winListeners.set(name, [...(winListeners.get(name) || []), fn]);
      },
    },
    location: { protocol: "http:", host: "127.0.0.1:8000", search: "" },
    localStorage: { getItem: () => null, setItem() {} },
    WebSocket: FakeWS,
    fetch: async () => ({
      ok: true,
      json: async () => ({
        languages: [
          { code: "en", label: "English" },
          { code: "zh", label: "中文" },
        ],
      }),
    }),
    setTimeout(fn, delay) {
      const id = nextTimerId++;
      timers.set(id, { fn, delay });
      return id;
    },
    clearTimeout(id) {
      if (timers.delete(id)) clearedTimers.push(id);
    },
    Date,
  };
  if (withRaf) {
    sandbox.requestAnimationFrame = (fn) => {
      const id = nextRafId++;
      rafQueue.set(id, fn);
      return id;
    };
    sandbox.cancelAnimationFrame = (id) => {
      rafQueue.delete(id);
    };
  }

  vm.createContext(sandbox);
  vm.runInContext(I18N_SRC, sandbox);
  vm.runInContext(RECOVERY_SRC, sandbox);
  vm.runInContext(STUDENT_SRC.replace(/init\(\);\s*$/, ""), sandbox);

  return {
    sandbox,
    getEl,
    sockets,
    timers,
    clearedTimers,
    get fragmentCount() { return fragmentCount; },
    get rafFlushCount() { return rafFlushCount; },
    flushRaf() {
      const pending = [...rafQueue.entries()];
      rafQueue.clear();
      for (const [, fn] of pending) {
        rafFlushCount += 1;
        fn();
      }
    },
    emitDoc(name) {
      for (const fn of docListeners.get(name) || []) fn();
    },
    emitWin(name) {
      for (const fn of winListeners.get(name) || []) fn();
    },
    run(code) { return vm.runInContext(code, sandbox); },
  };
}

test("DOM_CAP trims live cards to 90, DocumentFragment batches bursts in 1 rAF, and load-older preserves scroll", async () => {
  const h = makeHarness({ withRaf: true });
  await h.run("init()");
  h.run('state.lang = "en"; state.code = "1234";');
  h.run('handleMessage({ type: "joined", seq_head: 0, history_from: 1, languages: [], session_state: "live", recording: false, speaking: false, inference_state: "ready", lesson_id: "l1" })');

  // Verify scroll listener is registered with { passive: true }
  const scrollOpts = h.getEl("cards")._listenerOptions.get("scroll");
  assert.ok(scrollOpts && scrollOpts[0] && scrollOpts[0].passive === true);

  // Burst 150 captions before a single animation frame fires
  for (let seq = 1; seq <= 150; seq++) {
    h.run(`handleMessage(${JSON.stringify({
      type: "caption",
      seq,
      ja: `発話${seq}`,
      text: `Utterance ${seq}`,
      lang: "en",
      delay_ms: 50,
      created_at: "2026-05-01T09:15:30+09:00",
    })})`);
  }
  // Nothing rendered yet until rAF fires (single coalesced frame)
  assert.equal(h.getEl("cards").children.length, 0);
  h.flushRaf();
  assert.equal(h.rafFlushCount, 1);
  assert.ok(h.fragmentCount >= 1);

  const cardsContainer = h.getEl("cards");
  const cardNodes = () => cardsContainer.children.filter((c) => c.classList.contains("card"));
  assert.equal(cardNodes().length, 90);
  assert.equal(cardNodes()[0].dataset.seq, "61");
  assert.equal(cardNodes().at(-1).dataset.seq, "150");
  assert.ok(cardNodes().at(-1).classList.contains("latest"));

  // Top child is #load-older-btn showing 60 hidden older captions
  const loadOlder = cardsContainer.children[0];
  assert.equal(loadOlder.id, "load-older-btn");
  assert.match(loadOlder.textContent, /60/);

  // Replace the last 50 by older cards without moving the first previously visible card.
  cardsContainer.scrollTop = 0;
  const first = cardNodes()[0];
  first.getBoundingClientRect = () => ({
    top: cardsContainer.children.indexOf(first) * 40 - cardsContainer.scrollTop,
  });
  const before = first.getBoundingClientRect().top;
  loadOlder.dispatch("click");
  assert.equal(cardNodes().length, 90);
  assert.equal(cardNodes()[0].dataset.seq, "11");
  assert.equal(cardNodes().at(-1).dataset.seq, "100");
  assert.equal(first.getBoundingClientRect().top, before);
  assert.equal(cardsContainer.scrollTop, 50 * 40);
  assert.equal(h.run("state.following"), false);

  // Returning via #latest-btn re-trims DOM back to 90 and resets unread count
  h.getEl("latest-btn").dispatch("click");
  assert.equal(cardNodes().length, 90);
  assert.equal(cardNodes()[0].dataset.seq, "61");
  assert.equal(h.run("state.following"), true);
});

for (const timing of ["before", "after"]) {
  test(`final caption just ${timing} end reaches the DOM before a same-frame lesson change`, async () => {
    const h = makeHarness();
    await h.run("init()");
    h.run('state.lang = "en"; state.code = "1234"; connect(null)');
    const socket = h.sockets[0];
    socket.emit("open");
    const receive = (msg) => socket.emit("message", { data: JSON.stringify(msg) });
    receive({ type: "joined", session_state: "live", lesson_id: "old", history_from: 1 });
    const end = { type: "session", state: "ended", lesson_id: "old" };
    const final = { type: "caption", seq: 1, lang: "en", ja: "最後", text: "Last" };
    if (timing === "after") receive(end);
    receive(final);
    if (timing === "before") receive(end);
    const cards = h.getEl("cards");
    assert.equal(cards.querySelector(".card")?.querySelector(".text").textContent, "Last");
    receive({ type: "session", state: "live", lesson_id: "new" });
    assert.equal(cards.children.length, 0);
    receive({ type: "caption", seq: 1, lang: "en", ja: "最初", text: "First" });
    assert.equal(cards.children.length, 0);
    h.flushRaf();
    assert.deepEqual(cards.children.map((node) => node.querySelector(".text").textContent), ["First"]);
  });
}

test("late final captions extend the visible window without rescanning every retained card", async () => {
  const h = makeHarness();
  await h.run("init()");
  h.run('state.lang = "en"; state.code = "1234"; connect(null)');
  const socket = h.sockets[0];
  socket.emit("open");
  const receive = (msg) => socket.emit("message", { data: JSON.stringify(msg) });
  const caption = (seq) => ({ type: "caption", seq, lang: "en", ja: "説明" + seq, text: "Note " + seq });
  receive({ type: "joined", session_state: "live", lesson_id: "old", history_from: 1 });
  for (let seq = 1; seq <= 90; seq++) receive(caption(seq));
  receive({ type: "session", state: "ended", lesson_id: "old" });

  const cards = h.getEl("cards");
  let reads = 0;
  let heightReads = 0;
  const height = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(cards), "scrollHeight").get;
  Object.defineProperty(cards, "scrollHeight", {
    get() { heightReads++; return height.call(cards); },
  });
  for (const card of cards.children) {
    const data = card.dataset;
    Object.defineProperty(card, "dataset", { get() { reads++; return data; } });
  }
  for (let seq = 91; seq <= 98; seq++) {
    receive(caption(seq));
    assert.equal(cards.children.at(-1).querySelector(".text").textContent, "Note " + seq);
    assert.equal(cards.children.length, 91); // 古い履歴を読み込むボタンと字幕90件
  }
  assert.ok(reads < 90, `retained cards read ${reads} times for 8 new captions`);
  h.flushRaf();
  assert.equal(heightReads, 1, "scroll once per frame after the final captions");
  assert.equal(cards.scrollTop, height.call(cards));
  assert.equal(cards.children[1].dataset.seq, "9");
  assert.equal(cards.children[0].id, "load-older-btn");
  assert.ok(cards.children.at(-1).classList.contains("latest"));

  // 切替による全画面の更新がまだなら、新着分だけの描画では旧言語が残る。
  h.getEl("lang-select").value = "zh";
  h.getEl("lang-select").dispatch("change");
  receive({ ...caption(99), lang: "zh", text: "说明99" });
  assert.ok(cards.children.slice(1).every((node) => node.dataset.lang === "zh"));
  assert.equal(cards.children[1].querySelector(".text").textContent, "説明10");
  receive({ ...caption(10), lang: "zh", text: "说明10" });
  assert.equal(cards.children[1].querySelector(".text").textContent, "说明10");
  const previous = cards.children.at(-1);
  cards.getBoundingClientRect = () => ({ bottom: 600 });
  previous.getBoundingClientRect = () => ({ bottom: 900 });
  receive({ ...caption(100), lang: "zh", text: "说明100" });
  cards.scrollTop = 400;
  cards.dispatch("scroll");
  h.flushRaf();
  assert.equal(cards.scrollTop, 400);
  assert.equal(h.run("state.following"), false);
  h.getEl("latest-btn").dispatch("click");
  receive({ ...caption(101), lang: "zh", text: "说明101" });
  receive({ type: "session", state: "live", lesson_id: "new" });
  cards.scrollTop = 0;
  h.flushRaf();
  assert.equal(cards.children.length, 0);
  assert.equal(cards.scrollTop, 0);
});

test("tail progress transitions speaking -> translating -> idle on caption, and clears on non-live / timeout", async () => {
  const h = makeHarness({ withRaf: false });
  await h.run("init()");
  h.run('state.lang = "en"; state.code = "1234";');
  h.run('handleMessage({ type: "joined", seq_head: 0, history_from: 1, languages: [], session_state: "live", recording: false, speaking: false, inference_state: "ready", lesson_id: "l1" })');

  // Speaking starts -> #tail-progress attached at bottom of #cards with stage="speaking"
  h.run('handleMessage({ type: "speaking", on: true })');
  let tail = h.getEl("cards").children.at(-1);
  assert.equal(tail.id, "tail-progress");
  assert.equal(tail.dataset.stage, "speaking");
  assert.equal(tail.textContent, "Speaking…");

  // Speaking ends while live -> transitions to stage="translating"
  h.run('handleMessage({ type: "speaking", on: false })');
  tail = h.getEl("cards").children.at(-1);
  assert.equal(tail.id, "tail-progress");
  assert.equal(tail.dataset.stage, "translating");
  assert.equal(tail.textContent, "Translating…");

  // New live caption arrives -> clears translating indicator
  h.run('handleMessage({ type: "caption", seq: 1, ja: "テスト", text: "Test", lang: "en", delay_ms: 40, created_at: "2026-05-01T00:05:09Z" })');
  assert.equal(h.getEl("cards").children.filter((c) => c.id === "tail-progress").length, 0);
  // Card timestamp uses server created_at
  const card = h.getEl("cards").children[0];
  assert.equal(card.dataset.createdAt, "2026-05-01T00:05:09Z");
  const expectedTime = new Date("2026-05-01T00:05:09Z").toLocaleTimeString([], {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  });
  assert.equal(card.querySelector(".time").textContent, expectedTime);

  // Fallback timeout clears stuck translating state
  h.run('handleMessage({ type: "speaking", on: true })');
  h.run('handleMessage({ type: "speaking", on: false })');
  assert.equal(h.run("state.tailStage"), "translating");
  const translatingTimer = [...h.timers.values()].at(-1);
  translatingTimer.fn();
  assert.equal(h.run("state.tailStage"), "idle");
  assert.equal(h.getEl("cards").children.filter((c) => c.id === "tail-progress").length, 0);
});

test("reading earlier captions keeps a bounded window and can page forward without skipping unread captions", async () => {
  const h = makeHarness();
  await h.run("init()");
  h.run('state.lang = "en"; state.code = "1234";');
  const cards = h.getEl("cards");
  const rows = () => cards.children.filter(c => c.classList.contains("card"));
  const append = seq => {
    h.run(`handleMessage({ type: "caption", seq: ${seq}, lang: "en", ja: "原文", text: "Test" })`);
    h.flushRaf();
  };
  for (let i = 1; i <= 100; ++i) append(i);
  cards.scrollTop = 400;
  cards.dispatch("scroll");
  h.flushRaf();
  const anchor = rows()[10];
  for (let i = 101; i <= 300; ++i) {
    append(i);
    assert.ok(rows().length <= 90);
    assert.equal(rows()[10], anchor);
    assert.equal(cards.scrollTop, 400);
  }
  assert.equal(h.run("state.unreadCount"), 200);
  const read = new Set(rows().map(c => Number(c.dataset.seq)));
  for (let page = 0; page < 5; ++page) {
    cards.scrollTop = cards.scrollHeight - cards.clientHeight;
    cards.dispatch("scroll");
    h.flushRaf();
    assert.equal(rows().length, 90);
    for (const row of rows()) read.add(Number(row.dataset.seq));
  }
  assert.deepEqual([...read], Array.from({ length: 290 }, (_, i) => i + 11));
  assert.equal(h.run("state.following"), true);
  assert.equal(h.run("state.unreadCount"), 0);
  assert.equal(rows().at(-1).dataset.seq, "300");
});

test("unread badge counts new captions while scrolled up, and font/ja toggles keep bottom scroll when following", async () => {
  const h = makeHarness({ withRaf: false });
  await h.run("init()");
  h.run('state.lang = "en"; state.code = "1234";');
  h.run('handleMessage({ type: "joined", seq_head: 0, history_from: 1, languages: [], session_state: "live", recording: false, speaking: false, inference_state: "ready", lesson_id: "l1" })');

  h.run('handleMessage({ type: "caption", seq: 1, ja: "一", text: "One", lang: "en", delay_ms: 10 })');
  h.run("setFollowing(false);");
  h.run('handleMessage({ type: "caption", seq: 2, ja: "二", text: "Two", lang: "en", delay_ms: 10 })');
  h.run('handleMessage({ type: "caption", seq: 3, ja: "三", text: "Three", lang: "en", delay_ms: 10 })');
  assert.equal(h.getEl("latest-btn").hidden, false);
  assert.equal(h.getEl("latest-btn").textContent, "▼ Latest (2)");

  h.getEl("latest-btn").dispatch("click");
  assert.equal(h.getEl("latest-btn").hidden, true);
  assert.equal(h.getEl("latest-btn").textContent, "▼ Latest");

  // While following, font size & ja toggle pin scrollTop to scrollHeight
  h.getEl("cards").scrollTop = 0;
  h.run('applyFontSize("l")');
  assert.equal(h.getEl("cards").scrollTop, h.getEl("cards").scrollHeight);
  h.getEl("cards").scrollTop = 0;
  h.run("applyShowJa(false)");
  assert.equal(h.getEl("cards").scrollTop, h.getEl("cards").scrollHeight);
});

test("initial connection error, manual/online/visibility reconnect, and disconnected language switch", async () => {
  const h = makeHarness({ withRaf: false });
  await h.run("init()");
  h.run('state.lang = "en"; state.code = "1234";');

  // 1. Initial connection fails before joined -> explicit #join-error shown
  h.run("connect(null);");
  h.sockets.at(-1).emit("close");
  assert.equal(h.getEl("join-error").hidden, false);
  assert.match(h.getEl("join-error").textContent, /Could not connect/i);

  // 2. Connect & join succeeds, receives caption 1
  h.run("connect(null);");
  const ws1 = h.sockets.at(-1);
  ws1.emit("open");
  h.run('handleMessage({ type: "joined", seq_head: 0, history_from: 1, languages: [], session_state: "live", recording: false, speaking: false, inference_state: "ready", lesson_id: "l1" })');
  h.run('handleMessage({ type: "caption", seq: 1, ja: "一", text: "One", lang: "en", delay_ms: 10 })');
  assert.equal(h.getEl("reconnect-btn").hidden, true);

  // 3. Disconnect -> shows #reconnect-btn and schedules backoff timer
  ws1.emit("close");
  assert.equal(h.getEl("reconnect-btn").hidden, false);
  const timerId = h.run("state.retryTimerId");
  assert.ok(timerId !== null);

  // 4. Switch language while disconnected -> records langChangedWhileDisconnected
  h.getEl("lang-select").value = "zh";
  h.getEl("lang-select").dispatch("change");
  assert.equal(h.run("state.langChangedWhileDisconnected"), true);

  // 5. Clicking #reconnect-btn cancels backoff timer, resets retryDelayMs, and requests last_seq=0 in zh
  h.getEl("reconnect-btn").dispatch("click");
  assert.ok(h.clearedTimers.includes(timerId));
  assert.equal(h.run("state.retryDelayMs"), 1000);
  const ws2 = h.sockets.at(-1);
  ws2.emit("open");
  assert.deepEqual(ws2.sent[0], {
    type: "join",
    role: "student",
    code: "1234",
    lang: "zh",
    last_seq: 0,
    lesson_id: "l1",
  });

  // 6. Online event triggers immediate reconnect after another disconnect
  h.run('handleMessage({ type: "joined", seq_head: 1, history_from: 1, languages: [], session_state: "live", recording: false, speaking: false, inference_state: "ready", lesson_id: "l1" })');
  ws2.emit("close");
  const beforeOnline = h.sockets.length;
  h.emitWin("online");
  assert.equal(h.sockets.length, beforeOnline + 1);
  const ws3 = h.sockets.at(-1);
  ws3.emit("open");
  // まだ中国語の字幕は1件も受信していない。英語の1番で復元を飛ばさない。
  assert.equal(ws3.sent[0].last_seq, 0);

  // 7. Blocker 3 regression: switching language while WebSocket is CONNECTING sends last_seq=0 on open
  h.run('handleMessage({ type: "joined", seq_head: 1, history_from: 1, languages: [], session_state: "live", recording: false, speaking: false, inference_state: "ready", lesson_id: "l1" })');
  ws3.emit("close");
  h.emitWin("online");
  const ws4 = h.sockets.at(-1);
  assert.equal(ws4.readyState, 0); // CONNECTING
  h.getEl("lang-select").value = "en";
  h.getEl("lang-select").dispatch("change");
  assert.equal(h.run("state.langChangedWhileDisconnected"), true);
  ws4.emit("open");
  assert.deepEqual(ws4.sent[0], {
    type: "join",
    role: "student",
    code: "1234",
    lang: "en",
    last_seq: 0,
    lesson_id: "l1",
  });
});

for (const fallback of [false, true]) {
  test(`再送できない番号でも受信済みの訳を言語別に保持する (中国語未訳=${fallback})`, async () => {
    const h = makeHarness();
    await h.run("init()");
    h.run('state.lang = "en"; state.code = "1234"; connect(null)');
    const socket = h.sockets[0];
    socket.emit("open");
    const receive = (msg) => socket.emit("message", { data: JSON.stringify(msg) });
    const select = (lang) => {
      h.getEl("lang-select").value = lang;
      h.getEl("lang-select").dispatch("change");
      h.flushRaf();
    };
    const texts = () => h.getEl("cards").children.map((node) => node.querySelector(".text").textContent);
    receive({ type: "joined", session_state: "live", lesson_id: "l1", history_from: 1 });
    receive({ type: "caption", seq: 1, lang: "en", ja: "一", text: "One" });
    h.flushRaf();
    assert.deepEqual(texts(), ["One"]);
    select("zh");
    assert.deepEqual(texts(), ["一"]);
    receive({ type: "caption", seq: 1, lang: "zh", ja: "一", text: fallback ? "一" : "壹", untranslated: fallback });
    receive({ type: "caption", seq: 2, lang: "zh", ja: "二", text: "贰" });
    h.flushRaf();
    assert.deepEqual(texts(), [fallback ? "一" : "壹", "贰"]);
    select("en");
    // サーバーが再送できるのは直近の2番だけ。
    receive({ type: "caption", seq: 2, lang: "en", ja: "二", text: "Two" });
    h.flushRaf();
    assert.deepEqual(texts(), ["One", "Two"]);
    select("zh");
    assert.deepEqual(texts(), [fallback ? "一" : "壹", "贰"]);
    select("en");
    receive({ type: "caption", seq: 1, lang: "en", ja: "一", text: "一", untranslated: true });
    h.flushRaf();
    assert.deepEqual(texts(), ["One", "Two"]);
    socket.emit("close");
    h.emitWin("online");
    const next = h.sockets.at(-1);
    next.emit("open");
    assert.equal(next.sent[0].last_seq, 2);
    next.emit("message", { data: JSON.stringify({
      type: "joined", session_state: "live", lesson_id: "l2", history_from: 1,
    }) });
    select("zh");
    next.emit("message", { data: JSON.stringify({ type: "caption", seq: 1, lang: "zh", ja: "新", text: "新课" }) });
    select("en");
    assert.deepEqual(texts(), ["新"]);
  });
}

for (const timing of ["online", "offline", "fallback"]) {
  test(`再接続は選択言語で訳を取得済みの範囲だけを飛ばす (${timing})`, async () => {
    const h = makeHarness({ withRaf: false });
    await h.run("init()");
    h.run('state.lang = "en"; state.code = "1234"; connect(null)');
    const join = (seq, floor = 1) => h.run(`handleMessage({
      type: "joined", seq_head: ${seq}, history_from: ${floor}, languages: [],
      session_state: "live", recording: false, speaking: false, inference_state: "ready", lesson_id: "l1"
    })`);
    const caption = (seq, lang, untranslated = false) => h.run(`handleMessage(${JSON.stringify({
      type: "caption", seq, lang, ja: "原文" + seq,
      text: (untranslated ? "原文" : lang) + seq, untranslated, delay_ms: 10,
    })})`);
    const texts = () => h.getEl("cards").children
      .filter((node) => node.classList.contains("card")).map((node) => node.querySelector(".text").textContent);
    const reconnect = () => {
      h.emitWin("online");
      const socket = h.sockets.at(-1);
      socket.emit("open");
      return socket.sent[0];
    };
    const first = h.sockets.at(-1);
    first.emit("open");
    join(0);
    for (let i = 1; i <= 4; i++) caption(i, "en");
    if (timing === "offline") first.emit("close");
    h.getEl("lang-select").value = "zh";
    h.getEl("lang-select").dispatch("change");
    if (timing === "offline") {
      assert.equal(reconnect().last_seq, 0);
      join(4);
    }
    caption(1, "zh");
    if (timing === "fallback") caption(2, "zh", true);
    caption(3, "zh");
    caption(4, "en");
    h.sockets.at(-1).emit("close");
    const request = reconnect();
    assert.equal(request.lang, "zh");
    assert.equal(request.last_seq, 1);
    assert.deepEqual(texts(), ["zh1", "原文2", "zh3", "原文4"]);
    join(4);
    for (let i = request.last_seq + 1; i <= 4; i++) caption(i, "zh");
    assert.deepEqual(texts(), ["zh1", "zh2", "zh3", "zh4"]);
    h.sockets.at(-1).emit("close");
    assert.equal(reconnect().last_seq, 4);
    join(4, 3);
    caption(5, "zh", true);
    caption(6, "zh");
    h.sockets.at(-1).emit("close");
    assert.equal(reconnect().last_seq, 4);
    join(6, 6);
    h.sockets.at(-1).emit("close");
    assert.equal(reconnect().last_seq, 6);
  });
}
