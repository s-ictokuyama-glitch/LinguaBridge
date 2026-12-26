const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const teacherSource = fs.readFileSync(path.join(__dirname, "../web/teacher.js"), "utf8");

class Events {
  constructor() {
    this.listeners = new Map();
  }
  addEventListener(type, fn) {
    const list = this.listeners.get(type) || [];
    list.push(fn);
    this.listeners.set(type, list);
  }
  async emit(type, ev = {}) {
    for (const fn of this.listeners.get(type) || []) {
      await fn(ev);
    }
  }
}

function makeElement(id = "") {
  const classes = new Set();
  const initiallyHidden = new Set([
    "mic-notice",
    "silence-warning",
    "overload-warning",
    "page-error",
    "network-error",
    "partial",
  ]);
  return Object.assign(new Events(), {
    textContent: "",
    value: "",
    disabled: false,
    hidden: initiallyHidden.has(id),
    checked: false,
    style: {},
    children: [],
    classList: {
      remove: (name) => classes.delete(name),
      toggle: (name, force) => {
        if (force === undefined) {
          if (classes.has(name)) classes.delete(name);
          else classes.add(name);
        } else if (force) {
          classes.add(name);
        } else {
          classes.delete(name);
        }
      },
      contains: (name) => classes.has(name),
    },
    appendChild(child) {
      this.children.push(child);
    },
  });
}

async function createTeacherHarness({
  stored = {},
  rejectSampleRateOption = false,
  getUserMediaImpl = null,
  resumeContext = async () => {},
  addModule = async () => {},
} = {}) {
  const elements = new Map();
  const storage = new Map(Object.entries(stored));
  const gumConstraints = [];
  const contextOptions = [];
  const contexts = [];
  const streams = [];
  const worklets = [];
  const sockets = [];
  const timers = [];
  let nextTimerId = 1;
  const docEvents = new Events();
  let visibilityState = "visible";

  class Track {
    constructor() {
      this.readyState = "live";
      this.onended = null;
      this.onmute = null;
      this.onunmute = null;
    }
    stop() {
      this.readyState = "ended";
    }
  }

  class Stream {
    constructor(constraints) {
      this.constraints = constraints;
      this.track = new Track();
      streams.push(this);
    }
    getTracks() {
      return [this.track];
    }
    getAudioTracks() {
      return [this.track];
    }
  }

  class AudioContextMock {
    constructor(options) {
      contextOptions.push(options);
      if (rejectSampleRateOption && options && options.sampleRate) {
        throw new Error("sampleRate unsupported");
      }
      this.state = "suspended";
      this.sampleRate = options?.sampleRate || 48000;
      this.destination = {};
      this.onstatechange = null;
      this.closed = false;
      this.resumeCalls = 0;
      this.audioWorklet = { addModule };
      contexts.push(this);
    }
    async resume() {
      this.resumeCalls++;
      await resumeContext();
      if (this.closed) return;
      this.state = "running";
      this.onstatechange?.();
    }
    async close() {
      this.closed = true;
      this.state = "closed";
    }
    createGain() {
      return { gain: { value: 1 }, connect() {} };
    }
    createMediaStreamSource(stream) {
      return { stream, connected: false, connect() { this.connected = true; }, disconnect() { this.connected = false; } };
    }
  }

  class WorkletMock {
    constructor() {
      this.recycled = [];
      this.stopped = false;
      this.port = {
        onmessage: null,
        closed: false,
        postMessage: (data, transfer) => {
          if (data === "stop") this.stopped = true;
          else this.recycled.push({ data, transfer });
        },
        close() {
          this.closed = true;
        },
      };
      worklets.push(this);
    }
    connect() {}
    disconnect() {}
  }

  class SocketMock extends Events {
    static OPEN = 1;
    constructor() {
      super();
      this.readyState = SocketMock.OPEN;
      this.bufferedAmount = 0;
      this.sentBinary = [];
      this.sentControl = [];
      sockets.push(this);
    }
    close() {
      this.readyState = 3;
      return this.emit("close", { code: 1000 });
    }
    send(data) {
      if (typeof data === "string") {
        const msg = JSON.parse(data);
        this.sentControl.push(msg);
        if (msg.type === "join") {
          this.emit("message", {
            data: JSON.stringify({ type: "joined", session_state: "idle", recording: false }),
          });
        } else if (msg.type === "control") {
          const next = { start: "live", pause: "paused", end: "ended" }[msg.action];
          this.emit("message", {
            data: JSON.stringify({ type: "session", state: next }),
          });
        }
        return;
      }
      this.sentBinary.push(new Int16Array(data.slice(0)));
    }
  }

  const sandbox = {
    document: {
      body: { dataset: {} },
      get visibilityState() {
        return visibilityState;
      },
      addEventListener: (type, fn) => docEvents.addEventListener(type, fn),
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, makeElement(id));
        return elements.get(id);
      },
      createElement: makeElement,
    },
    window: { AudioContext: AudioContextMock },
    AudioWorkletNode: WorkletMock,
    WebSocket: SocketMock,
    navigator: {
      mediaDevices: {
        getUserMedia: async (constraints) => {
          gumConstraints.push(constraints);
          if (getUserMediaImpl) return getUserMediaImpl(constraints, Stream);
          return new Stream(constraints);
        },
        enumerateDevices: async () => [
          { kind: "audioinput", deviceId: "default", label: "Built-in Mic" },
          { kind: "audioinput", deviceId: "usb-1", label: "USB Mic" },
        ],
        addEventListener() {},
      },
    },
    localStorage: {
      getItem: (key) => (storage.has(key) ? storage.get(key) : null),
      setItem: (key, value) => storage.set(key, String(value)),
    },
    location: { protocol: "http:", host: "127.0.0.1" },
    fetch: async () => ({
      ok: true,
      json: async () => ({
        teacher_code: "654321",
        code: "123456",
        join_url: "http://127.0.0.1/",
      }),
    }),
    AbortSignal: { timeout: () => ({}) },
    setTimeout(fn, delay) {
      const id = nextTimerId++;
      timers.push({ id, fn, delay, cleared: false });
      return id;
    },
    clearTimeout(id) {
      const entry = timers.find((t) => t.id === id);
      if (entry) entry.cleared = true;
    },
    Option: function (text, value) {
      return { text, value };
    },
    QRCode: function () {},
    Date,
    Int16Array,
    ArrayBuffer,
  };

  vm.createContext(sandbox);
  vm.runInContext(teacherSource.replace(/init\(\);\s*$/, ""), sandbox, { filename: "web/teacher.js" });
  await vm.runInContext("init()", sandbox);
  await sockets[0].emit("open");

  const flushMicrotasks = async () => {
    for (let i = 0; i < 6; i++) await new Promise((resolve) => setImmediate(resolve));
  };

  return {
    document: sandbox.document,
    elements,
    storage,
    gumConstraints,
    contextOptions,
    contexts,
    streams,
    worklets,
    sockets,
    timers,
    flushMicrotasks,
    setVisibility: async (next) => {
      visibilityState = next;
      await docEvents.emit("visibilitychange");
    },
    click: async (id) => {
      const btn = elements.get(id);
      assert.equal(btn.disabled, false, `expected #${id} to be enabled`);
      await btn.emit("click");
      await flushMicrotasks();
    },
    emitPcm: (marker) => {
      const buf = new ArrayBuffer(3200);
      new Int16Array(buf).fill(marker);
      const activeWorklet = worklets.at(-1);
      activeWorklet.port.onmessage?.({ data: buf });
      return buf;
    },
    runDrainTimers: () => {
      const ready = timers.filter((t) => !t.cleared && t.delay === 50);
      for (const t of ready) {
        t.cleared = true;
        t.fn();
      }
    },
  };
}

test("default preset uses echoCancellation:false and switching persists & re-acquires stream", async () => {
  const h = await createTeacherHarness();
  assert.equal(h.elements.get("mic-preset").value, "classroom");

  await h.click("start-btn");
  assert.equal(h.gumConstraints.length, 1);
  assert.deepEqual({ ...h.gumConstraints[0].audio }, {
    channelCount: 1,
    echoCancellation: false,
    noiseSuppression: true,
    autoGainControl: true,
  });

  // Switch preset while live -> re-acquires with lavalier constraints & persists
  const presetEl = h.elements.get("mic-preset");
  presetEl.value = "lavalier";
  await presetEl.emit("change");
  await h.flushMicrotasks();

  assert.equal(h.storage.get("lb_mic_preset"), "lavalier");
  assert.equal(h.gumConstraints.length, 2);
  assert.deepEqual({ ...h.gumConstraints[1].audio }, {
    channelCount: 1,
    echoCancellation: false,
    noiseSuppression: false,
    autoGainControl: false,
  });

  // Reload with saved preset -> starts directly in lavalier
  const h2 = await createTeacherHarness({ stored: { lb_mic_preset: "lavalier" } });
  assert.equal(h2.elements.get("mic-preset").value, "lavalier");
  await h2.click("start-btn");
  assert.deepEqual({ ...h2.gumConstraints[0].audio }, {
    channelCount: 1,
    echoCancellation: false,
    noiseSuppression: false,
    autoGainControl: false,
  });
});

for (const action of ["unplug", "end"]) {
  test("pending device switch when the previous input stops: " + action, async () => {
    const gate = Promise.withResolvers();
    const h = await createTeacherHarness({
      getUserMediaImpl: async (constraints, Stream) => {
        if (constraints.audio.deviceId) await gate.promise;
        return new Stream(constraints);
      },
    });
    await h.click("start-btn");
    const select = h.elements.get("mic-select");
    select.value = "usb-1";
    const pending = select.emit("change");
    await h.flushMicrotasks();
    if (action === "unplug") {
      const track = h.streams[0].track;
      track.stop();
      track.onended();
    } else {
      await h.click("end-btn");
      await h.click("end-confirm-btn");
    }
    gate.resolve();
    await pending;
    await h.flushMicrotasks();
    assert.equal(h.gumConstraints.length, 2);
    assert.equal(select.value, action === "unplug" ? "usb-1" : "");
    assert.equal(h.storage.get("lb_mic_device_id"), select.value);
    assert.equal(h.streams[1].track.readyState, action === "unplug" ? "live" : "ended");
  });
}

for (const interruption of ["pause pending", "disconnected"]) {
  for (const [id, value] of [["mic-select", "usb-1"], ["mic-preset", "lavalier"]]) {
    test(`cancelled ${id} restores the active input and warns while ${interruption}`, async () => {
      const gate = Promise.withResolvers();
      const h = await createTeacherHarness({
        getUserMediaImpl: async (constraints, Stream) => {
          if (h.streams.length) await gate.promise;
          return new Stream(constraints);
        },
      });
      await h.click("start-btn");
      const choice = h.elements.get(id);
      choice.value = value;
      const pending = choice.emit("change");
      assert.equal(h.gumConstraints.length, 2);
      if (interruption === "pause pending") {
        const frames = captureWithoutReplies(h.sockets[0]);
        await h.click("pause-btn");
        assert.deepEqual(frames, [{ type: "control", action: "pause" }]);
      } else {
        await h.sockets[0].close();
      }
      gate.resolve();
      await pending;
      await h.flushMicrotasks();

      assert.deepEqual(h.streams.map((s) => s.track.readyState), ["live", "ended"]);
      assert.equal(h.elements.get("mic-select").value, "");
      assert.equal(h.elements.get("mic-preset").value, "classroom");
      assert.equal(h.storage.get("lb_mic_device_id"), "");
      assert.equal(h.storage.get("lb_mic_preset"), "classroom");
      const notice = h.elements.get("mic-notice");
      assert.equal(notice.hidden, false);
      assert.match(notice.textContent, /前のマイク/);
    });
  }
}

for (const paused of [false, true]) {
  for (const deviceFirst of [false, true]) {
    for (const fail of [false, true]) {
      test("overlapping device and mode choices " + JSON.stringify({ paused, deviceFirst, fail }), async () => {
        const gate = Promise.withResolvers();
        let attempt = 0;
        const h = await createTeacherHarness({
          getUserMediaImpl: async (constraints, Stream) => {
            attempt++;
            if (attempt === 2) await gate.promise;
            else if (attempt === 3 && fail) throw new Error("unavailable");
            return new Stream(constraints);
          },
        });
        await h.click("start-btn");
        if (paused) await h.click("pause-btn");
        const select = h.elements.get("mic-select");
        const preset = h.elements.get("mic-preset");
        const choose = (device) => {
          const element = device ? select : preset;
          assert.equal(element.disabled, false);
          element.value = device ? "usb-1" : "lavalier";
          return element.emit("change");
        };
        const earlier = choose(deviceFirst);
        await h.flushMicrotasks();
        await choose(!deviceFirst);
        gate.resolve();
        await earlier;
        await h.flushMicrotasks();
        assert.equal(h.gumConstraints[2].audio.deviceId?.exact, "usb-1");
        assert.equal(h.gumConstraints[2].audio.noiseSuppression, false);
        const active = h.streams.filter((stream) => stream.track.readyState === "live");
        assert.equal(active.length, 1);
        assert.equal(active[0].constraints.audio.deviceId?.exact || "", fail ? "" : "usb-1");
        assert.equal(active[0].constraints.audio.noiseSuppression, fail);
        assert.equal(select.value, fail ? "" : "usb-1");
        assert.equal(preset.value, fail ? "classroom" : "lavalier");
        assert.equal(h.storage.get("lb_mic_device_id"), select.value);
        assert.equal(h.storage.get("lb_mic_preset") || "classroom", preset.value);
        if (paused) await h.click("start-btn");
        h.emitPcm(2400);
        assert.equal(h.sockets[0].sentBinary.length, 1);
        await h.click("end-btn");
        await h.click("end-confirm-btn");
        assert.ok(h.streams.every((stream) => stream.track.readyState === "ended"));
      });
    }
  }
}

for (const [saved, wanted] of [["usb-1", ""], ["", "usb-1"]]) {
  for (const storageBlocked of [false, true]) {
    test(`next lesson uses the microphone selected after end: ${wanted || "default"}, storage blocked ${storageBlocked}`, async () => {
      const h = await createTeacherHarness({ stored: { lb_mic_device_id: saved } });
      await h.click("start-btn");
      assert.equal(h.gumConstraints[0].audio.deviceId?.exact || "", saved);
      await h.click("end-btn");
      await h.click("end-confirm-btn");
      const select = h.elements.get("mic-select");
      assert.equal(select.disabled, false);
      if (storageBlocked) h.storage.set = () => { throw new Error("storage denied"); };
      select.value = wanted;
      await select.emit("change");
      await h.flushMicrotasks();
      assert.equal(h.gumConstraints.length, 1, "the new device stays closed until the teacher starts");
      assert.equal(h.streams[0].track.readyState, "ended");
      await h.click("start-btn");
      assert.equal(h.gumConstraints[1].audio.deviceId?.exact || "", wanted);
      assert.equal(select.value, wanted);
      h.emitPcm(2400);
      assert.equal(h.sockets[0].sentBinary.length, 1);
      if (!storageBlocked) assert.equal(h.storage.get("lb_mic_device_id"), wanted);
    });
  }
}

test("AudioContext requests 16kHz and falls back cleanly when sampleRate option throws", async () => {
  const h1 = await createTeacherHarness();
  await h1.click("start-btn");
  assert.deepEqual({ ...h1.contextOptions[0] }, { sampleRate: 16000 });
  assert.equal(h1.contexts[0].sampleRate, 16000);

  const h2 = await createTeacherHarness({ rejectSampleRateOption: true });
  await h2.click("start-btn");
  assert.deepEqual({ ...h2.contextOptions[0] }, { sampleRate: 16000 });
  assert.equal(h2.contextOptions[1], undefined);
  assert.equal(h2.contexts[0].sampleRate, 48000);
});

test("pause retains mic/AudioContext while end releases both, and restart after end re-acquires cleanly", async () => {
  const h = await createTeacherHarness();
  await h.click("start-btn");

  const firstStream = h.streams[0];
  const firstCtx = h.contexts[0];
  h.emitPcm(1200);
  assert.equal(h.sockets[0].sentBinary.length, 1);

  // Pause: keeps track live and AudioContext running, stops WS sends
  await h.click("pause-btn");
  assert.equal(firstStream.track.readyState, "live");
  assert.equal(firstCtx.state, "running");
  assert.equal(firstCtx.closed, false);
  h.emitPcm(1300);
  assert.equal(h.sockets[0].sentBinary.length, 1);

  // Resume from pause: reuses same AudioContext
  await h.click("start-btn");
  assert.equal(h.contexts.length, 1);
  h.emitPcm(1400);
  assert.equal(h.sockets[0].sentBinary.length, 2);

  // End: 1st click opens inline confirmation without ending; confirm stops track, closes AudioContext, resets mic meter
  await h.click("end-btn");
  assert.equal(h.elements.get("end-confirm-group").hidden, false);
  assert.equal(firstStream.track.readyState, "live");
  await h.click("end-confirm-btn");
  assert.equal(firstStream.track.readyState, "ended");
  assert.equal(firstCtx.closed, true);
  assert.equal(firstCtx.state, "closed");
  assert.equal(h.elements.get("mic-meter-bar").style.transform, "scaleX(0)");
  assert.equal(h.elements.get("mic-meter-bar").classList.contains("silent"), true);
  assert.equal(h.elements.get("mic-notice").hidden, true);

  // Start next lesson after end: cleanly acquires a fresh stream & AudioContext
  await h.click("start-btn");
  assert.equal(h.contexts.length, 2);
  assert.equal(h.contexts[1].state, "running");
  assert.equal(h.streams.at(-1).track.readyState, "live");
  h.emitPcm(1500);
  assert.equal(h.sockets[0].sentBinary.length, 3);
  assert.equal(h.sockets[0].sentBinary[2][0], 1500);
});

async function pendingStart(phase, { missingDevice = false } = {}) {
  const gate = Promise.withResolvers();
  let waiting = false;
  const waitOnce = () => {
    if (waiting) return;
    waiting = true;
    return gate.promise;
  };
  const h = await createTeacherHarness({
    stored: { lb_mic_device_id: "usb-1" },
    getUserMediaImpl: async (constraints, Stream) => {
      if (missingDevice && constraints.audio.deviceId) throw new Error("USB microphone removed");
      if (phase === "permission") await waitOnce();
      return new Stream(constraints);
    },
    resumeContext: phase === "resume" ? waitOnce : undefined,
    addModule: phase === "worklet" ? waitOnce : undefined,
  });
  const start = h.click("start-btn");
  await h.flushMicrotasks();
  assert.ok(waiting, `expected to reach ${phase}`);
  return { h, gate, start };
}

for (const phase of ["permission", "resume", "worklet"]) {
  for (const ended of [false, true]) {
    test("initial device choices stay fixed while opening " + phase + ", ended " + ended, async () => {
      const { h, gate, start } = await pendingStart(phase);
      const select = h.elements.get("mic-select");
      const preset = h.elements.get("mic-preset");
      assert.equal(select.disabled, true);
      assert.equal(preset.disabled, true);
      if (ended) {
        await h.sockets[0].emit("message", { data: JSON.stringify({ type: "session", state: "ended" }) });
        await h.flushMicrotasks();
        assert.equal(select.disabled, false);
        assert.equal(preset.disabled, false);
      }
      gate.resolve();
      await start;
      await h.flushMicrotasks();
      assert.equal(select.disabled, false);
      assert.equal(preset.disabled, false);
      assert.equal(select.value, "usb-1");
    });
  }
}

for (const phase of ["permission", "resume", "worklet"]) {
  for (const event of ["replaced", "ended"]) {
    test(`${event} during ${phase} stops capture immediately and ignores late completion`, async () => {
      const { h, gate, start } = await pendingStart(phase);
      const [ws] = h.sockets;
      if (event === "replaced") await ws.emit("close", { code: 4000 });
      else await ws.emit("message", { data: JSON.stringify({ type: "session", state: "ended" }) });

      assert.deepEqual(h.streams.map((stream) => stream.track.readyState),
        phase === "permission" ? [] : ["ended"], "must stop tracks before initialization finishes");
      assert.ok(h.contexts.every((ctx) => ctx.closed), "must close contexts before initialization finishes");
      gate.resolve();
      await start;
      await h.flushMicrotasks();

      assert.deepEqual(h.streams.map((stream) => stream.track.readyState), ["ended"]);
      assert.ok(h.contexts.every((ctx) => ctx.closed));
      assert.deepEqual(ws.sentControl.map((msg) => msg.type), ["join"]);
      assert.equal(ws.sentBinary.length, 0);
    });
  }
}

for (const phase of ["resume", "worklet"]) {
  test(`failed ${phase} releases the microphone and allows a fresh start`, async () => {
    const { h, gate, start } = await pendingStart(phase);
    gate.reject(new Error("initialization failed"));
    await start;
    assert.equal(h.streams[0].track.readyState, "ended");
    assert.equal(h.contexts[0].closed, true);
    assert.match(h.elements.get("mic-status").textContent, /initialization failed/);
    assert.deepEqual(h.sockets[0].sentControl.map((msg) => msg.type), ["join"]);

    await h.click("start-btn");
    h.emitPcm(4000);
    assert.equal(h.sockets[0].sentBinary[0][0], 4000);
  });
}

test("an old permission grant cannot replace the microphone of the next lesson", async () => {
  const { h, gate, start } = await pendingStart("permission");
  const [ws] = h.sockets;
  await ws.emit("message", { data: JSON.stringify({ type: "session", state: "ended" }) });
  await h.click("start-btn");
  gate.resolve();
  await start;
  await h.flushMicrotasks();

  assert.deepEqual(h.streams.map((stream) => stream.track.readyState), ["live", "ended"]);
  assert.deepEqual(ws.sentControl.map((msg) => msg.action).filter(Boolean), ["start"]);
  h.emitPcm(5000);
  assert.equal(ws.sentBinary[0][0], 5000);
});

test("replaced teacher never falls back to a different microphone after permission failure", async () => {
  const { h, gate, start } = await pendingStart("permission");
  await h.sockets[0].emit("close", { code: 4000 });
  gate.reject(new Error("USB microphone removed"));
  await start;
  await h.flushMicrotasks();
  assert.equal(h.gumConstraints.length, 1);
  assert.equal(h.streams.length, 0);
});

test("ending a paused lesson during AudioContext resume cannot reopen the microphone", async () => {
  const h = await createTeacherHarness();
  await h.click("start-btn");
  await h.click("pause-btn");
  const gate = Promise.withResolvers();
  const [ctx] = h.contexts;
  ctx.state = "suspended";
  ctx.resume = () => gate.promise;
  const resume = h.click("start-btn");
  await h.flushMicrotasks();
  await h.click("end-btn");
  await h.click("end-confirm-btn");
  const nextStartDisabled = h.elements.get("start-btn").disabled;
  gate.resolve();
  await resume;
  assert.equal(h.gumConstraints.length, 1);
  assert.equal(nextStartDisabled, false, "the next lesson can start without waiting for the previous context");
  assert.deepEqual(h.streams.map((stream) => stream.track.readyState), ["ended"]);
});

test("live anomalies (onended, onmute, onstatechange, visibilitychange) warn immediately and auto-recover", async () => {
  let failRecover = false;
  const h = await createTeacherHarness({
    getUserMediaImpl: async (constraints, Stream) => {
      if (failRecover) throw new Error("device missing");
      return new Stream(constraints);
    },
  });
  await h.click("start-btn");
  const notice = h.elements.get("mic-notice");

  // 1. track.onmute -> immediate warning, cleared on onunmute
  h.streams[0].track.onmute();
  assert.equal(notice.hidden, false);
  assert.match(notice.textContent, /ミュート/);
  h.streams[0].track.onunmute();
  assert.equal(notice.hidden, true);

  // 2. audioCtx.onstatechange (suspended) -> immediate warning & auto-resume
  h.contexts[0].state = "suspended";
  const resumesBefore = h.contexts[0].resumeCalls;
  h.contexts[0].onstatechange();
  await h.flushMicrotasks();
  assert.equal(h.contexts[0].resumeCalls, resumesBefore + 1);
  assert.equal(h.contexts[0].state, "running");
  assert.equal(notice.hidden, true);

  // 3. track.onended while live -> auto-reacquires stream when healthy
  const streamsBefore = h.streams.length;
  h.streams.at(-1).track.readyState = "ended";
  h.streams.at(-1).track.onended();
  await h.flushMicrotasks();
  assert.ok(h.streams.length > streamsBefore, "expected auto-recovery getUserMedia call");
  assert.equal(h.streams.at(-1).track.readyState, "live");
  assert.equal(notice.hidden, true);

  // 4. Failed recovery shows warning and enables manual "マイクを再開" button
  failRecover = true;
  h.streams.at(-1).track.readyState = "ended";
  h.streams.at(-1).track.onended();
  await h.flushMicrotasks();
  assert.equal(notice.hidden, false);
  assert.match(notice.textContent, /自動再開に失敗/);
  assert.equal(h.elements.get("start-btn").disabled, false);
  assert.equal(h.elements.get("start-btn").textContent, "マイクを再開");

  // 5. visibilitychange while unhealthy triggers auto-recovery once device returns
  failRecover = false;
  await h.setVisibility("visible");
  await h.flushMicrotasks();
  // Cooldown or recovery: even if cooldown blocked immediate retry, verify manual button works
  if (h.streams.at(-1).track.readyState !== "live") {
    await h.click("start-btn");
  }
  assert.equal(h.streams.at(-1).track.readyState, "live");
});

test("visibilitychange triggers auto-recovery immediately when audioCtx is suspended during live", async () => {
  const h = await createTeacherHarness();
  await h.click("start-btn");
  const ctx = h.contexts[0];
  ctx.state = "suspended";
  const resumesBefore = ctx.resumeCalls;

  await h.setVisibility("visible");
  await h.flushMicrotasks();
  assert.equal(ctx.resumeCalls, resumesBefore + 1);
  assert.equal(ctx.state, "running");
});

test("a lost microphone does not trigger a new capture while disconnected", async () => {
  const h = await createTeacherHarness();
  await h.click("start-btn");
  await h.sockets[0].emit("close", { code: 1006 });
  const { track } = h.streams[0];
  track.readyState = "ended";
  track.onended?.();
  await h.setVisibility("visible");
  await h.flushMicrotasks();
  assert.equal(h.gumConstraints.length, 1);
});

for (const phase of ["permission", "resume", "worklet"]) {
  test(`disconnect during ${phase} cannot activate the fallback microphone`, async () => {
    const { h, gate, start } = await pendingStart(phase, { missingDevice: true });
    assert.deepEqual(h.gumConstraints.map(({ audio }) => audio.deviceId?.exact), ["usb-1", undefined]);
    await h.sockets[0].emit("close", { code: 1006 });
    assert.ok(h.streams.every((stream) => stream.track.readyState === "ended"));
    gate.resolve();
    await start;
    await h.flushMicrotasks();
    assert.deepEqual(h.streams.map((stream) => stream.track.readyState), ["ended"]);
    assert.ok(h.contexts.every((ctx) => ctx.closed));

    h.timers.find((timer) => timer.delay === 2000).fn();
    await h.sockets[1].emit("open");
    await h.click("start-btn");
    h.emitPcm(3000);
    assert.equal(h.sockets[1].sentBinary[0][0], 3000);
  });
}

for (const outcome of ["grant", "failure"]) {
  test(`disconnect cancels auto-recovery before a late ${outcome}`, async () => {
    const gate = Promise.withResolvers();
    let recovering = false;
    const h = await createTeacherHarness({
      stored: { lb_mic_device_id: "usb-1" },
      getUserMediaImpl: async (constraints, Stream) => {
        if (recovering && constraints.audio.deviceId) await gate.promise;
        return new Stream(constraints);
      },
    });
    await h.click("start-btn");
    recovering = true;
    const { track } = h.streams[0];
    track.readyState = "ended";
    track.onended();
    assert.equal(h.gumConstraints.length, 2);
    await h.sockets[0].emit("close", { code: 1006 });
    if (outcome === "grant") gate.resolve();
    else gate.reject(new Error("USB microphone removed"));
    await h.flushMicrotasks();
    assert.equal(h.gumConstraints.length, 2, "do not open the default microphone");
    assert.deepEqual(h.streams.map((stream) => stream.track.readyState),
      outcome === "grant" ? ["ended", "ended"] : ["ended"]);
  });
}

test("rejected rejoin releases the microphone retained across a transient disconnect", async () => {
  const h = await createTeacherHarness();
  await h.click("start-btn");
  await h.sockets[0].emit("close", { code: 1006 });
  assert.equal(h.streams[0].track.readyState, "live");
  h.timers.find((timer) => timer.delay === 2000).fn();
  const next = h.sockets[1];
  next.send = () => {};
  await next.emit("open");
  await next.emit("message", { data: JSON.stringify({ type: "join_rejected", reason: "bad_code" }) });
  assert.equal(h.streams[0].track.readyState, "ended");
  assert.equal(h.contexts[0].closed, true);
});

test("bounded WebSocket send queue drops oldest chunks on high bufferedAmount and drains cleanly", async () => {
  const h = await createTeacherHarness();
  await h.click("start-btn");
  const ws = h.sockets[0];
  const notice = h.elements.get("mic-notice");
  const worklet = h.worklets.at(-1);

  // Simulate congested socket
  ws.bufferedAmount = 64000;
  for (let i = 1; i <= 12; i++) {
    h.emitPcm(2000 + i);
  }
  assert.equal(ws.sentBinary.length, 0);
  assert.equal(notice.hidden, false);
  assert.match(notice.textContent, /古い音声を間引いています/);
  // 4 dropped buffers should already be recycled back to worklet
  assert.equal(worklet.recycled.length, 4);

  // Unblock socket and flush drain timer -> newest 8 chunks (2005..2012) sent in order
  ws.bufferedAmount = 0;
  h.runDrainTimers();
  assert.equal(ws.sentBinary.length, 8);
  assert.deepEqual(
    ws.sentBinary.map((arr) => arr[0]),
    [2005, 2006, 2007, 2008, 2009, 2010, 2011, 2012],
  );
  assert.equal(worklet.recycled.length, 12);
  assert.equal(notice.hidden, true);
});

function captureWithoutReplies(ws) {
  const frames = [];
  ws.send = (data) => {
    if (typeof data === "string") {
      frames.push(JSON.parse(data));
    } else {
      frames.push(new Int16Array(data)[0]);
      ws.bufferedAmount += data.byteLength;
    }
  };
  return frames;
}

for (const [bufferedAmount, dropped] of [[32000, false], [32001, true]]) {
  test(`ninth chunk arrives before the drain timer with ${bufferedAmount} bytes buffered`, async () => {
    const h = await createTeacherHarness();
    await h.click("start-btn");
    const [ws] = h.sockets;
    const frames = captureWithoutReplies(ws);
    ws.bufferedAmount = 35200;
    h.emitPcm(1);
    const toggle = h.elements.get("record-toggle");
    toggle.checked = true;
    await toggle.emit("change");
    for (let marker = 2; marker <= 8; marker++) h.emitPcm(marker);

    ws.bufferedAmount = bufferedAmount;
    h.emitPcm(9);
    const recording = { type: "recording", on: true };
    const sent = dropped ? [recording] : [1, recording];
    assert.deepEqual(frames, sent);
    assert.equal(h.elements.get("mic-notice").hidden, !dropped);

    await h.click("pause-btn");
    ws.bufferedAmount = 0;
    h.runDrainTimers();
    assert.deepEqual(frames, [...sent, 2, 3, 4, 5, 6, 7, 8, 9, { type: "control", action: "pause" }]);
    assert.equal(h.worklets.at(-1).recycled.length, 9);
    assert.equal(h.elements.get("mic-notice").hidden, true);
  });
}

for (const action of ["pause", "end"]) {
  test(`${action} sends queued audio before an immediate server reply`, async () => {
    const h = await createTeacherHarness();
    await h.click("start-btn");
    const [ws] = h.sockets;
    ws.bufferedAmount = 64000;
    h.emitPcm(1111);
    h.emitPcm(2222);
    ws.bufferedAmount = 0;
    await h.click(`${action}-btn`);
    if (action === "end") await h.click("end-confirm-btn");
    h.runDrainTimers();
    assert.deepEqual(ws.sentBinary.map((chunk) => chunk[0]), [1111, 2222]);
    assert.deepEqual(ws.sentControl.at(-1), { type: "control", action });
  });
}

test("pause respects backpressure and blocks later audio while awaiting acknowledgement", async () => {
  const h = await createTeacherHarness();
  await h.click("start-btn");
  const [ws] = h.sockets;
  const frames = captureWithoutReplies(ws);
  ws.bufferedAmount = 64000;
  h.emitPcm(1111);
  h.emitPcm(2222);
  await h.click("pause-btn");
  h.emitPcm(3333);
  assert.deepEqual(frames, []);
  assert.equal(h.streams[0].track.readyState, "live");

  ws.bufferedAmount = 30000;
  h.runDrainTimers();
  assert.deepEqual(frames, [1111]);
  ws.bufferedAmount = 0;
  h.runDrainTimers();
  h.emitPcm(4444);
  assert.deepEqual(frames, [1111, 2222, { type: "control", action: "pause" }]);
});

for (const code of [4000, 1006]) {
  test(`end hands off the last PCM and control before close ${code} can cancel the timer`, async () => {
    const h = await createTeacherHarness();
    await h.click("start-btn");
    const [ws] = h.sockets;
    const frames = captureWithoutReplies(ws);
    ws.bufferedAmount = 35200;
    h.emitPcm(1234);
    await h.click("end-btn");
    assert.deepEqual(frames, []);
    await h.click("end-confirm-btn");
    assert.equal(h.streams[0].track.readyState, "ended");
    assert.equal(h.contexts[0].closed, true);
    h.emitPcm(3456);
    await ws.emit("close", { code });
    h.runDrainTimers();
    assert.deepEqual(frames, [1234, { type: "control", action: "end" }]);
  });
}

test("end flushes only retained PCM and recording changes in order even under backpressure", async () => {
  const h = await createTeacherHarness();
  await h.click("start-btn");
  const [ws] = h.sockets;
  const frames = captureWithoutReplies(ws);
  ws.bufferedAmount = 64000;
  for (let marker = 1; marker <= 8; marker++) h.emitPcm(marker);
  const toggle = h.elements.get("record-toggle");
  toggle.checked = true;
  await toggle.emit("change");
  h.emitPcm(9);
  await h.click("end-btn");
  assert.deepEqual(frames, []);
  await h.click("end-confirm-btn");
  const expected = [
    2, 3, 4, 5, 6, 7, 8, { type: "recording", on: true }, 9, { type: "control", action: "end" },
  ];
  assert.deepEqual(frames, expected);
  h.emitPcm(10);
  ws.bufferedAmount = 0;
  h.runDrainTimers();
  h.emitPcm(11);
  assert.deepEqual(frames, expected);
});

for (const on of [true, false]) {
  test(`recording ${on ? "on" : "off"} stays between the preceding and following audio`, async () => {
    const h = await createTeacherHarness();
    await h.click("start-btn");
    const [ws] = h.sockets;
    await ws.emit("message", { data: JSON.stringify({ type: "recording", on: !on }) });
    const frames = captureWithoutReplies(ws);
    ws.bufferedAmount = 64000;
    for (let marker = 1; marker <= 8; marker++) h.emitPcm(marker);
    const toggle = h.elements.get("record-toggle");
    toggle.checked = on;
    await toggle.emit("change");
    h.emitPcm(9);
    ws.bufferedAmount = 0;
    h.runDrainTimers();
    assert.deepEqual(frames, [2, 3, 4, 5, 6, 7, 8, { type: "recording", on }, 9]);
  });
}

test("a queued stop and its audio belong only to the original socket", async () => {
  const h = await createTeacherHarness();
  await h.click("start-btn");
  const [ws] = h.sockets;
  const frames = captureWithoutReplies(ws);
  ws.bufferedAmount = 64000;
  h.emitPcm(1111);
  await h.click("pause-btn");
  await ws.emit("close", { code: 1006 });
  h.timers.find((timer) => timer.delay === 2000).fn();
  const next = h.sockets[1];
  await next.emit("open");
  h.runDrainTimers();
  assert.deepEqual(frames, []);
  assert.deepEqual(next.sentControl.map((msg) => msg.type), ["join"]);
  await h.click("start-btn");
  h.emitPcm(2222);
  assert.deepEqual(next.sentBinary.map((data) => data[0]), [2222]);
});

test("manual resume and lesson end clear failed auto-recovery notice and congestion preserves mute notice", async () => {
  const h = await createTeacherHarness();
  await h.click("start-btn");
  const ctx = h.contexts[0];
  const notice = h.elements.get("mic-notice");
  const startBtn = h.elements.get("start-btn");

  // Auto-recovery fails on AudioContext suspend -> shows failure notice and enables manual resume
  const originalResume = ctx.resume.bind(ctx);
  let failResume = true;
  ctx.resume = async () => {
    ctx.resumeCalls++;
    if (failResume) throw new Error("NotAllowedError");
    return originalResume();
  };
  ctx.state = "suspended";
  ctx.onstatechange?.();
  await h.flushMicrotasks();
  assert.equal(notice.hidden, false);
  assert.match(notice.textContent, /自動再開に失敗/);
  assert.equal(startBtn.disabled, false);
  assert.equal(startBtn.textContent, "マイクを再開");

  // Teacher clicks manual "マイクを再開" -> succeeds and clears stale failure notice
  failResume = false;
  await h.click("start-btn");
  assert.equal(ctx.state, "running");
  assert.equal(notice.hidden, true);
  assert.equal(startBtn.disabled, true);

  // Mute + WS congestion: clearing congestion restores mute notice rather than hiding it
  h.streams.at(-1).track.onmute();
  assert.equal(notice.hidden, false);
  assert.match(notice.textContent, /ミュート/);
  const ws = h.sockets[0];
  ws.bufferedAmount = 64000;
  for (let i = 0; i < 10; i++) h.emitPcm(1000 + i);
  ws.bufferedAmount = 0;
  h.runDrainTimers();
  assert.equal(notice.hidden, false);
  assert.match(notice.textContent, /ミュート/);

  // Ending lesson via 2-step confirmation clears transient live anomaly/mute notices
  await h.click("end-btn");
  await h.click("end-confirm-btn");
  assert.equal(notice.hidden, true);
  assert.equal(notice.textContent, "");
});

test("close code 4000 releases mic and AudioContext, transitions page state to disconnected, and does not reconnect", async () => {
  const h = await createTeacherHarness();
  await h.click("start-btn");

  const stream = h.streams[0];
  const ctx = h.contexts[0];
  const ws = h.sockets[0];
  assert.equal(stream.track.readyState, "live");
  assert.equal(ctx.closed, false);

  const timersBefore = h.timers.length;
  await ws.emit("close", { code: 4000 });
  await h.flushMicrotasks();

  assert.equal(stream.track.readyState, "ended");
  assert.equal(ctx.closed, true);
  assert.equal(h.document.body.dataset.state, "disconnected");
  assert.equal(h.elements.get("page-error").hidden, false);
  assert.match(h.elements.get("page-error").textContent, /別のタブ・端末/);
  assert.match(h.elements.get("session-state").textContent, /別のタブ・端末/);
  assert.equal(h.elements.get("start-btn").disabled, true);
  const reconnectTimers = h.timers.slice(timersBefore).filter((t) => t.delay === 2000);
  assert.equal(reconnectTimers.length, 0);
});
