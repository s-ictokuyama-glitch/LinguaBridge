"use strict";

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");
const { isDeepStrictEqual } = require("node:util");
const crypto = require("node:crypto");
const { spawnSync } = require("node:child_process");

const SYNC_COMMIT = "5cb0687de6eb0a9641beed2e7a16e6f486628bdb";
const DEVICES = ["mic-a", "mic-b", ""];
const tick = () => new Promise((resolve) => setImmediate(resolve));

class Violation extends Error {
  constructor(property, expected, actual) {
    super(property);
    this.detail = { property, expected, actual };
  }
}

function requireProperty(condition, property, expected, actual) {
  if (!condition) throw new Violation(property, expected, actual);
}

class Events {
  constructor() { this.listeners = new Map(); }
  addEventListener(name, callback) {
    this.listeners.set(name, [...this.listeners.get(name) || [], callback]);
  }
  emit(name, event = {}) {
    for (const callback of this.listeners.get(name) || []) {
      const result = callback(event);
      if (result?.then) result.catch((error) => { this.error = error; });
    }
  }
}

function element() {
  return Object.assign(new Events(), {
    textContent: "", value: "", disabled: false, hidden: false,
    style: {}, classList: { remove() {}, toggle() {} },
    appendChild() {},
  });
}

function stream(identity, device, live = true) {
  const track = { readyState: live ? "live" : "ended",
    stop() { this.readyState = "ended"; } };
  return { identity, device, getTracks: () => [track], getAudioTracks: () => [track] };
}

class Contract {
  constructor(initial) {
    this.context = initial.context;
    this.active = { identity: "old", device: "mic-a", live: initial.live };
    this.latest = null;
    this.requests = [];
    this.calls = [];
    this.start = null;
    this.starts = 0;
    this.selections = 0;
    this.sent = [];
    this.notice = "";
  }
  acquire(intent, device) {
    const request = { id: this.requests.length, intent, device, status: "pending" };
    this.requests.push(request);
    this.latest = request;
    this.calls.push({ kind: "gum", device, owner: request.id, pending: true });
  }
  afterResume() {
    const changed = this.start.initial !== this.latest?.id;
    if (this.start.wasPending || changed) this.start.phase = "request";
    else if (!this.active.live) {
      this.acquire("recover", this.active.device);
      this.start.phase = "request";
    } else this.finishStart();
    this.progress();
  }
  finishStart() {
    this.start.phase = this.context === "running" && this.active.live ? "sent" : "failed";
    if (this.start.phase === "sent") {
      this.sent.push({ identity: this.active.identity, device: this.active.device });
    }
  }
  progress() {
    if (this.start?.phase === "request" && this.latest?.status !== "pending") this.finishStart();
  }
  apply(event) {
    if (event.kind === "start") {
      this.starts++;
      this.start = { phase: "resume", initial: this.latest?.id,
        wasPending: this.latest?.status === "pending" };
      if (this.context === "running") this.afterResume();
      else this.calls.push({ kind: "resume", pending: true });
    } else if (event.kind === "select") {
      this.selections++;
      this.acquire("select", event.device);
    } else {
      const call = this.calls[event.call];
      call.pending = false;
      call.ok = event.ok;
      if (call.kind === "resume") {
        if (event.ok) {
          this.context = "running";
          this.afterResume();
        } else this.start.phase = "failed";
      } else if (call.owner === this.latest.id) {
        if (event.ok) {
          this.active = { identity: `call-${event.call}`, device: call.device, live: true };
          this.latest.status = "ready";
          this.notice = this.latest.intent === "recover" && call.device === "" ? "fallback" : "";
        } else if (this.latest.intent === "recover" && call.device !== "") {
          this.calls.push({ kind: "gum", device: "", owner: call.owner, pending: true });
        } else {
          this.latest.status = "failed";
          if (this.latest.intent === "select") this.notice = "selection_failure";
        }
        this.progress();
      }
    }
  }
  candidates() {
    const events = [];
    if (this.starts === 0) events.push({ kind: "start" });
    if (this.selections < 2) {
      for (const device of DEVICES) events.push({ kind: "select", device });
    }
    this.calls.forEach((call, index) => {
      if (call.pending) for (const ok of [true, false]) events.push({ kind: "complete", call: index, ok });
    });
    return events;
  }
  legal(event) {
    return event.kind !== "select" || event.device !== this.selection();
  }
  selection() {
    return this.latest?.status === "pending" && this.latest.intent === "select"
      ? this.latest.device : this.active.device;
  }
}

async function page(source, initial) {
  const elements = new Map();
  const calls = [];
  const streams = [stream("old", "mic-a", initial.live)];
  const connected = new Set();
  let bootstrapping = true;
  const saved = new Map([["lb_mic_device_id", "mic-a"]]);
  const sent = [];
  const defer = (kind, device, audio) => new Promise((resolve, reject) => {
    calls.push({ kind, device, audio, resolve, reject, pending: true });
  });
  const context = { state: initial.context,
    resume() {
      if (bootstrapping) return Promise.resolve();
      return defer("resume").then(() => { context.state = "running"; });
    },
    audioWorklet: { addModule: async () => {} },
    createGain() { return { gain: {}, connect() {} }; },
    createMediaStreamSource(input) {
      const outputs = new Set();
      return {
        connect(node) { outputs.add(node); connected.add(input); },
        disconnect(node) {
          if (node) outputs.delete(node);
          else outputs.clear();
          if (!outputs.size) connected.delete(input);
        },
      };
    },
  };
  class Socket extends Events {
    static OPEN = 1;
    constructor() { super(); this.readyState = Socket.OPEN; }
    send(data) {
      const message = JSON.parse(data);
      if (message.type === "control" && message.action === "pause") return;
      if (message.type !== "control" || message.action !== "start") {
        throw new Error(`unexpected send: ${data}`);
      }
      sent.push({ context: context.state, inputs: [...connected]
        .filter((input) => input.getAudioTracks()[0].readyState === "live")
        .map(({ identity, device }) => ({ identity, device })) });
    }
  }
  const sandbox = {
    document: { body: { dataset: {} }, getElementById(id) {
      if (!elements.has(id)) elements.set(id, element());
      return elements.get(id);
    }, createElement: element },
    location: { protocol: "http:", host: "teacher.test" },
    navigator: { mediaDevices: {
      enumerateDevices: async () => ["mic-a", "mic-b"].map((deviceId) => ({
        kind: "audioinput", deviceId, label: deviceId })),
      getUserMedia: ({ audio }) => bootstrapping ? Promise.resolve(streams[0])
        : defer("gum", audio.deviceId?.exact || "", audio),
      addEventListener() {},
    } },
    localStorage: { getItem: (key) => saved.get(key) || null,
      setItem(key, value) {
        if (!bootstrapping && initial.blocked) throw new Error("storage denied");
        saved.set(key, value);
      } },
    WebSocket: Socket, Option: function() {}, QRCode: function() {},
    AbortSignal: { timeout: () => ({}) }, setTimeout() {},
    fetch: async () => ({ ok: true, json: async () => ({
      teacher_code: "654321", code: "123456", join_url: "http://teacher.test/" }) }),
    window: { AudioContext: function() { return context; } },
    AudioWorkletNode: class { port = { postMessage() {}, close() {} }; connect() {} disconnect() {} },
  };
  vm.createContext(sandbox);
  if (!/init\(\);\s*$/.test(source)) throw new Error("teacher init entry changed");
  vm.runInContext(source.replace(/init\(\);\s*$/, ""), sandbox, { filename: "web/teacher.js" });
  await vm.runInContext("init()", sandbox);
  await tick();
  await vm.runInContext("microphone.ensureReady()", sandbox);
  bootstrapping = false;
  const socket = vm.runInContext("state.ws", sandbox);
  socket.emit("message", { data: JSON.stringify({ type: "joined", session_state: initial.session || "paused",
    recording: false, inference_state: "ready" }) });
  return { calls, streams, connected, saved, sent, elements,
    async apply(event) {
      if (event.kind === "end") {
        vm.runInContext('applySessionState("ended")', sandbox);
      } else if (event.kind === "disconnect") {
        socket.readyState = 3;
        socket.emit("close", { code: 1006 });
      } else if (event.kind === "unplug") {
        const track = streams[0].getAudioTracks()[0];
        track.stop();
        track.onended();
      } else if (event.kind !== "complete") {
        const target = elements.get({ start: "start-btn", pause: "pause-btn",
          select: "mic-select", preset: "mic-preset" }[event.kind]);
        if (target.disabled) {
          throw new Violation(initial.session ? "choice_controls" : "controls_available", "enabled control", event);
        }
        if (event.kind === "select") target.value = event.device;
        if (event.kind === "preset") target.value = event.preset;
        target.emit(event.kind === "start" || event.kind === "pause" ? "click" : "change");
      } else {
        const call = calls[event.call];
        if (!call?.pending) throw new Error(`unknown pending completion ${event.call}`);
        call.pending = false;
        if (event.ok) {
          if (call.kind === "gum") {
            call.stream = stream(`call-${event.call}`, call.device);
            streams.push(call.stream);
          }
          call.resolve(call.stream);
        } else call.reject(new Error("microphone or context denied"));
      }
      await tick();
      for (const target of elements.values()) if (target.error) throw target.error;
    },
  };
}

function compare(actual, expected) {
  const calls = actual.calls.map(({ kind, device, pending }) => ({ kind, device, pending }));
  const wanted = expected.calls.map(({ kind, device, pending }) => ({ kind, device, pending }));
  requireProperty(JSON.stringify(calls) === JSON.stringify(wanted), "request_contract", wanted, calls);
  const active = expected.active;
  const connected = [...actual.connected];
  const input = connected[0];
  const observed = { connected: connected.map((input) => input.identity), identity: input?.identity,
    device: input?.device, saved: actual.saved.get("lb_mic_device_id"),
    live: input?.getAudioTracks()[0].readyState === "live" };
  requireProperty(connected.length === 1 &&
    observed.identity === active.identity && observed.device === active.device &&
    observed.saved === active.device && observed.live === active.live,
  "input_ownership", active, observed);
  const leaked = actual.streams.filter((input) => input.identity !== active.identity &&
    input.getTracks().some((track) => track.readyState !== "ended")).map((input) => input.identity);
  requireProperty(leaked.length === 0, "superseded_cleanup", [], leaked);
  requireProperty(actual.sent.length === expected.sent.length && actual.sent.every((entry, index) =>
    entry.context === "running" && entry.inputs.length === 1 &&
    JSON.stringify(entry.inputs[0]) === JSON.stringify(expected.sent[index])),
  "start_contract", expected.sent, actual.sent);
  const selected = expected.selection();
  requireProperty(actual.elements.get("mic-select").value === selected, "selection_display",
    selected, actual.elements.get("mic-select").value);
  const notice = actual.elements.get("mic-notice");
  if (expected.notice === "fallback") {
    requireProperty(!notice.hidden && /既定のマイク/.test(notice.textContent), "fallback_notice",
      "visible default microphone notice", { hidden: notice.hidden, text: notice.textContent });
  } else if (expected.notice === "selection_failure") {
    requireProperty(!notice.hidden && /前のマイク/.test(notice.textContent), "selection_failure_notice",
      "visible retained microphone notice", { hidden: notice.hidden, text: notice.textContent });
  }
}

function eventText(event) {
  if (event.kind === "start") return "click_start";
  if (event.kind === "select") return `select:${event.device || "default"}`;
  if (event.kind === "preset") return `preset:${event.preset}`;
  if (event.kind !== "complete") return event.kind;
  return `complete:${event.call}:${event.ok ? "resolve" : "reject"}`;
}

// python scripts/formal/run.py --name teacher-microphone --run
// 機器一覧は固定し、各操作の後にマイクロタスクを消化する。抜去は旧トラックの ended のみ。
// 時限間は保存の可否にかかわらず次の取得と resume が成功すると仮定する。
// 取得2件の保留中に終了通知、抜去、切断、一時停止要求のいずれかが最大1回。
// 一時停止応答と再接続より前に取得が完了する。実機の音声と devicechange は対象外。
function* choiceTraces() {
  const initial = { live: true, context: "running" };
  const complete = (call, ok) => ({ kind: "complete", call, ok });
  for (const device of ["mic-b", ""]) for (const deviceFirst of [true, false]) {
    const choices = [{ kind: "select", device }, { kind: "preset", preset: "lavalier" }];
    if (!deviceFirst) choices.reverse();
    for (const blocked of [true, false]) {
      yield { initial: { ...initial, session: "ended", blocked },
        trace: [...choices, { kind: "start" }, complete(0, true), complete(1, true)] };
    }
    for (const session of ["live", "paused"]) {
      const interruptions = [null, "end", "unplug", "disconnect"];
      if (session === "live") interruptions.push("pause");
      for (const interruption of interruptions) {
        const prefix = interruption ? [...choices, { kind: interruption }] : choices;
        for (const first of [true, false]) for (const last of [true, false]) {
          const a = complete(0, first), b = complete(1, last);
          yield { initial: { ...initial, session }, trace: [...prefix, a, b] };
          yield { initial: { ...initial, session }, trace: [...prefix, b, a] };
        }
      }
    }
  }
}

async function replayChoices(actual, initial, trace, steps) {
  const between = initial.session === "ended";
  const previous = ["mic-a", "classroom"];
  let selected = previous, committed = previous;
  let connected = between ? [] : ["old"], live = connected;
  let ended = false;
  let interrupted = false;
  const requests = [];
  const select = actual.elements.get("mic-select");
  const preset = actual.elements.get("mic-preset");
  function expect(property, wanted, observed) {
    requireProperty(isDeepStrictEqual(wanted, observed), property, wanted, observed);
  }
  for (const event of trace) {
    steps.push(eventText(event));
    await actual.apply(event);
    if (event.kind === "select" || event.kind === "preset") {
      selected = [event.device ?? selected[0], event.preset ?? selected[1]];
      if (between) committed = selected;
      else requests.push(selected);
    } else if (event.kind === "start") {
      requests.push(selected);
    } else if (event.kind === "end") {
      ended = true;
      selected = committed;
      connected = live = [];
    } else if (event.kind === "unplug") {
      live = [];
    } else if (event.kind === "pause" || event.kind === "disconnect") {
      interrupted = true;
    } else if (between) {
      live = ["call-0"];
      if (event.call === 0) requests.push("resume");
      else connected = live;
    } else if (!ended && event.call === 1) {
      if (event.ok && !interrupted) {
        committed = selected;
        connected = live = ["call-1"];
      } else selected = committed;
    }
    const wanted = requests.map((pair) => pair === "resume" ? pair :
      { device: pair[0], noiseSuppression: pair[1] === "classroom", autoGainControl: pair[1] === "classroom" });
    const observed = actual.calls.map(({ kind, device, audio }) => kind === "resume" ? kind :
      { device, noiseSuppression: audio.noiseSuppression, autoGainControl: audio.autoGainControl });
    expect(between ? "next_lesson_input" : "choice_request", wanted, observed);
    expect(interrupted ? "interruption_display" : "choice_display", selected, [select.value, preset.value]);
    if (interrupted && isDeepStrictEqual(selected, committed)) {
      const notice = actual.elements.get("mic-notice");
      requireProperty(!notice.hidden && /前のマイク|前の設定/.test(notice.textContent),
        "interruption_notice", "visible previous input notice", { hidden: notice.hidden, text: notice.textContent });
    }
    expect("choice_saved", initial.blocked ? previous : committed,
      [actual.saved.get("lb_mic_device_id"), actual.saved.get("lb_mic_preset") || "classroom"]);
    expect("choice_connection", connected, [...actual.connected].map((s) => s.identity));
    expect("choice_tracks", live, actual.streams.filter((s) =>
      s.getAudioTracks()[0].readyState === "live").map((s) => s.identity));
    if (between) {
      const opening = requests.length > 0 && !connected.length;
      expect("choice_controls", [opening, opening], [select.disabled, preset.disabled]);
      expect("next_lesson_start", connected.length ? [{ context: "running",
        inputs: [{ identity: "call-0", device: selected[0] }] }] : [], actual.sent);
    }
  }
}

async function replay(source, initial, trace) {
  const actual = await page(source, initial);
  const steps = [];
  try {
    if (initial.session) {
      await replayChoices(actual, initial, trace, steps);
      return {};
    }
    const expected = new Contract(initial);
    compare(actual, expected);
    for (const event of trace) {
      steps.push(eventText(event));
      expected.apply(event);
      await actual.apply(event);
      compare(actual, expected);
    }
    return { expected };
  } catch (error) {
    if (!(error instanceof Violation)) throw error;
    return { violation: { ...error.detail, initial, trace: steps } };
  }
}

async function check(source, stopProperty = null) {
  const result = { status: "PASS", candidates: 0, illegal: 0, legal: 0,
    passed: 0, failed: 0, settled_prefixes: 0, choice_traces: 0, violations: [] };
  const queue = [...choiceTraces()];
  for (const live of [true, false]) for (const context of ["running", "suspended"]) {
    queue.push({ initial: { live, context }, trace: [] });
  }
  for (let cursor = 0; cursor < queue.length; cursor++) {
    const { initial, trace } = queue[cursor];
    queue[cursor] = null;
    result.candidates++;
    result.legal++;
    if (initial.session) result.choice_traces++;
    const outcome = await replay(source, initial, trace);
    if (outcome.violation) {
      result.failed++;
      result.status = "FAIL";
      if (!result.violations.some((entry) => entry.property === outcome.violation.property)) {
        result.violations.push(outcome.violation);
      }
      if (outcome.violation.property === stopProperty) return result;
      continue;
    }
    result.passed++;
    if (initial.session) { result.settled_prefixes++; continue; }
    const contract = outcome.expected;
    if (!contract.calls.some((call) => call.pending)) result.settled_prefixes++;
    for (const event of contract.candidates()) {
      if (!contract.legal(event)) { result.candidates++; result.illegal++; continue; }
      queue.push({ initial, trace: [...trace, event] });
    }
  }
  return result;
}

const MUTATIONS = [
  { name: "stale_result_attaches", property: "input_ownership",
    from: "if (micRequest !== request) {\n          stream.getTracks().forEach((track) => track.stop());",
    to: "if (false) {\n          stream.getTracks().forEach((track) => track.stop());" },
  { name: "stale_track_leaks", property: "superseded_cleanup",
    from: "if (micRequest !== request) {\n          stream.getTracks().forEach((track) => track.stop());",
    to: "if (micRequest !== request) {\n          void stream;" },
  { name: "start_does_not_follow_latest", property: "start_contract",
    from: "request = micRequest;\n          continue;", to: "break;" },
  { name: "recover_does_not_fallback", property: "request_contract",
    from: 'if (intent !== "recover" || !acquiredId) throw err;', to: "throw err;" },
  { name: "selection_display_not_updated", property: "selection_display",
    from: 'micSelect.value = found ? wanted : "";',
    to: 'micSelect.value = micReady ? "mic-b" : (found ? wanted : "");' },
  { name: "fallback_notice_missing", property: "fallback_notice",
    from: 'notice = "前回選んだマイクを使えませんでした。既定のマイクを使います。";', to: 'notice = "";' },
  { name: "failed_selection_notice_missing", property: "selection_failure_notice",
    from: 'showMicNotice(`このマイクを使えませんでした（${error.name}）。前のマイクのままです。`);',
    to: 'showMicNotice("");' },
  { name: "resume_control_disabled", property: "controls_available",
    from: "el.startBtn.disabled = ", to: "el.startBtn.disabled = true || " },
  { name: "next_lesson_uses_saved_device", property: "next_lesson_input",
    from: 'const initial = requestMic("recover", micDeviceId);',
    to: 'const initial = requestMic("recover", storageGet(STORAGE_MIC_DEVICE) || "");' },
  { name: "opening_preset_unlocked", property: "choice_controls",
    from: "if (micPreset) micPreset.disabled = true;", to: "" },
  { name: "preset_forgets_pending_device", property: "choice_request",
    from: "micRequest?.result === null ? micRequest.deviceId : micDeviceId", to: "micDeviceId" },
  { name: "device_forgets_pending_preset", property: "choice_request",
    from: "micRequest?.result === null ? micRequest.presetKey : micPresetKey", to: "micPresetKey" },
  { name: "unplug_reopens_previous_device", property: "choice_request",
    from: 'micRequest?.result === null ? micRequest : requestMic("recover", micDeviceId)',
    to: 'requestMic("recover", micDeviceId)' },
  { name: "end_displays_pending_device", property: "choice_display",
    from: 'cancelMicRequest("release");', to: 'cancelMicRequest("replace");' },
  { name: "interruption_displays_pending_choice", property: "interruption_display",
    from: 'if (reason !== "replace") restorePendingSelection();',
    to: 'if (reason === "release") restorePendingSelection();' },
  { name: "interruption_notice_missing", property: "interruption_notice",
    from: 'if (reason === "interrupt" && micRequest?.result === null && micRequest.intent !== "recover") {',
    to: "if (false) {" },
];

async function mutations(source, baseline) {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "teacher-microphone-"));
  const results = [];
  try {
    fs.mkdirSync(path.join(directory, "web"));
    const target = path.join(directory, "web/teacher.js");
    for (const mutation of MUTATIONS) {
      if (source.split(mutation.from).length !== 2) throw new Error(`mutation anchor changed: ${mutation.name}`);
      fs.writeFileSync(target, source.replace(mutation.from, mutation.to));
      const child = spawnSync(process.execPath, [__filename, "--source-root", directory,
        "--stop-on", mutation.property], { encoding: "utf8", timeout: 120000 });
      if (child.error) throw child.error;
      if (![0, 1].includes(child.status)) throw new Error(`mutation process failed: ${child.stdout}\n${child.stderr}`);
      const broken = JSON.parse(child.stdout);
      const witness = broken.bounded.violations.find((entry) => entry.property === mutation.property);
      results.push({ name: mutation.name, property: mutation.property,
        exit_code: child.status, detected: child.status === 1 && broken.status === "FAIL" && Boolean(witness), witness });
    }
    fs.writeFileSync(target, source);
    const restored = await check(fs.readFileSync(target, "utf8"));
    const restoredMatches = JSON.stringify(restored) === JSON.stringify(baseline);
    return { status: results.every((entry) => entry.detected) && restoredMatches ? "PASS" : "ERROR",
      results, restored: restored.status, restored_matches: restoredMatches };
  } finally {
    const resolved = path.resolve(directory);
    if (path.dirname(resolved) !== path.resolve(os.tmpdir()) ||
        !path.basename(resolved).startsWith("teacher-microphone-")) throw new Error("unsafe scratch directory");
    fs.rmSync(resolved, { recursive: true, force: true });
  }
}

async function main() {
  const began = process.hrtime.bigint();
  const options = { root: process.cwd(), mutation: false };
  for (let i = 2; i < process.argv.length; i++) {
    const option = process.argv[i];
    if (option === "--mutation-check") options.mutation = true;
    else if (["--source-root", "--json", "--stop-on"].includes(option) && process.argv[i + 1]) {
      options[option === "--source-root" ? "root" : option.slice(2)] = process.argv[++i];
    } else throw new Error(`invalid argument: ${option}`);
  }
  const source = fs.readFileSync(path.join(path.resolve(options.root), "web/teacher.js"), "utf8").replace(/\r\n/g, "\n");
  if (options["stop-on"] && !MUTATIONS.some((entry) => entry.property === options["stop-on"])) {
    throw new Error(`unknown property: ${options["stop-on"]}`);
  }
  const bounded = await check(source, options["stop-on"]);
  const report = { status: bounded.status, sync_commit: SYNC_COMMIT, node: process.version,
    source_sha256: crypto.createHash("sha256").update(source).digest("hex"),
    bounds: { initial_states: 4, selections: 2, starts: 1,
      selection_devices: DEVICES,
      choice_traces: "機器と集音モードを両順で変更。時限間は保存可否の両方で開始成功。" +
        "配信中・一時停止中は終了通知、旧機器の抜去、切断、介入なし、配信中のみ一時停止要求を含め、" +
        "一時停止応答・再接続前に取得2件の全成否・完了順を調べる",
      completions: "every success/failure order of pending getUserMedia/resume promises" }, bounded };
  if (options.mutation) {
    report.mutations = await mutations(source, bounded);
    if (report.mutations.status !== "PASS") report.status = "ERROR";
  }
  report.elapsed_seconds = Number(process.hrtime.bigint() - began) / 1e9;
  outputReport(report);
}

function outputReport(report) {
  const index = process.argv.indexOf("--json");
  const destination = index >= 0 ? process.argv[index + 1] : null;
  if (destination) {
    try {
      fs.mkdirSync(path.dirname(path.resolve(destination)), { recursive: true });
      fs.writeFileSync(destination, JSON.stringify(report, null, 2) + "\n");
    } catch (error) {
      report.status = "ERROR";
      report.output_error = error.message;
    }
  }
  const output = JSON.stringify(report, null, 2) + "\n";
  process.stdout.write(output);
  process.exitCode = report.status === "PASS" ? 0 : report.status === "FAIL" ? 1 : 2;
}

main().catch((error) => {
  outputReport({ status: "ERROR", error: error.stack });
});
