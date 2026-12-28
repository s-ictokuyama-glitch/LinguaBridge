// 先生ページ: 参加情報（QR・コード）表示、マイク→AudioWorklet→WS送信、配信制御、
// モニタリング（統計・入力レベル・無音/過負荷警告）。
// #10 では localhost で開く運用（getUserMedia のセキュアコンテキスト要件）。
"use strict";

const MIC_LEVEL_FULL_SCALE = 3000; // このRMS(int16)でメーター満杯とみなす
const DELAY_NOTICE_MS = 5000; // 生徒側 student.js の DELAY_NOTICE_MS と揃える。これ以上で遅延欄を黄にする
const TEACHER_CODE_MASK = "••••••";
const DEFAULT_MIC_PRESET = "classroom";
const MIC_PRESETS = {
  classroom: {
    label: "教室内蔵マイク",
    echoCancellation: false,
    noiseSuppression: true,
    autoGainControl: true,
  },
  lavalier: {
    label: "ピンマイク",
    echoCancellation: false,
    noiseSuppression: false,
    autoGainControl: false,
  },
};
const WS_BUFFERED_LIMIT_BYTES = 32000; // 1.0秒分のPCM16
const WS_SEND_QUEUE_MAX = 8; // 0.8秒分を上限とし、超過時は古いチャンクから間引く
const WS_DRAIN_INTERVAL_MS = 50;
const WS_CONGESTION_WARNING = "通信の遅延により古い音声を間引いています。回線状況を確認してください。";
const AUTO_RECOVER_MAX_ATTEMPTS = 3;
const AUTO_RECOVER_COOLDOWN_MS = 1000;
const TRANSCRIPT_FOLLOW_THRESHOLD_PX = 40;
const PREVIEW_MAX_ITEMS = 2;

const state = {
  ws: null,
  joined: false,
  acceptedTeacherCode: null,
  studentJoinCode: null,
  displayedStudentUrl: null,
  teacherSession: null,
  localTeacherCode: null,
  sessionState: "idle",
  recordingSaveError: null,
  startPending: null,
  stopPending: null,
  hasJoinInfo: false,
  lessonId: "",
  endConfirming: false,
  transcriptFollowing: true,
  languageLabels: new Map(),
  activeLangs: new Set(),
  translationPreviews: new Map(),
};

const el = {
  pageError: document.getElementById("page-error"),
  networkError: document.getElementById("network-error"),
  certWarning: document.getElementById("cert-warning"),
  localTeacherCodePanel: document.getElementById("local-teacher-code-panel"),
  localTeacherCode: document.getElementById("local-teacher-code"),
  toggleLocalTeacherCode: document.getElementById("toggle-local-teacher-code"),
  teacherJoinForm: document.getElementById("teacher-join-form"),
  teacherCode: document.getElementById("teacher-code"),
  teacherJoinBtn: document.getElementById("teacher-join-btn"),
  teacherJoinError: document.getElementById("teacher-join-error"),
  qr: document.getElementById("qr"),
  joinCode: document.getElementById("join-code"),
  joinCodeLive: document.getElementById("join-code-live"),
  joinUrl: document.getElementById("join-url"),
  sessionState: document.getElementById("session-state"),
  startBtn: document.getElementById("start-btn"),
  pauseBtn: document.getElementById("pause-btn"),
  endBtn: document.getElementById("end-btn"),
  endConfirmGroup: document.getElementById("end-confirm-group"),
  endConfirmBtn: document.getElementById("end-confirm-btn"),
  endCancelBtn: document.getElementById("end-cancel-btn"),
  micStatus: document.getElementById("mic-status"),
  micSelect: document.getElementById("mic-select"),
  micPreset: document.getElementById("mic-preset"),
  micNotice: document.getElementById("mic-notice"),
  recordToggle: document.getElementById("record-toggle"),
  recordIndicator: document.getElementById("record-indicator"),
  micMeterBar: document.getElementById("mic-meter-bar"),
  silenceWarning: document.getElementById("silence-warning"),
  overloadWarning: document.getElementById("overload-warning"),
  recordingWarning: document.getElementById("recording-warning"),
  inferenceWarning: document.getElementById("inference-warning"),
  translationPreview: document.getElementById("translation-preview"),
  translationPreviewList: document.getElementById("translation-preview-list"),
  statStudents: document.getElementById("stat-students"),
  statLangs: document.getElementById("stat-langs"),
  statDelay: document.getElementById("stat-delay"),
  delayCell: document.getElementById("delay-cell"),
  statAsrWait: document.getElementById("stat-asr-wait"),
  statAsrActive: document.getElementById("stat-asr-active"),
  statAsrMs: document.getElementById("stat-asr-ms"),
  statMtQueue: document.getElementById("stat-mt-queue"),
  statMtMs: document.getElementById("stat-mt-ms"),
  statCache: document.getElementById("stat-cache"),
  transcript: document.getElementById("transcript"),
  partial: document.getElementById("partial"),
};

// 表示中の partial の turn_id（#29）。同じ turn の asr_final が来たら消す
let partialTurnId = null;

function showPartial(msg) {
  partialTurnId = msg.turn_id;
  el.partial.textContent = msg.ja;
  el.partial.hidden = false;
}

function clearPartial(turnId) {
  // turnId 指定時は、その turn の partial を表示中のときだけ消す。
  // 指定なし（speaking:false・一時停止など）は無条件に消す
  if (turnId !== undefined && partialTurnId !== turnId) return;
  partialTurnId = null;
  el.partial.textContent = "";
  el.partial.hidden = true;
}

function clearElement(node) {
  if (!node) return;
  if (typeof node.replaceChildren === "function") {
    node.replaceChildren();
  } else {
    node.textContent = "";
    if (Array.isArray(node.children)) node.children.length = 0;
  }
}

function clearTranscript() {
  clearElement(el.transcript);
  state.transcriptFollowing = true;
}

function isTranscriptAtBottom() {
  if (!el.transcript) return true;
  const scrollHeight = el.transcript.scrollHeight ?? 0;
  const clientHeight = el.transcript.clientHeight ?? 0;
  const scrollTop = el.transcript.scrollTop ?? 0;
  return scrollHeight - scrollTop - clientHeight <= TRANSCRIPT_FOLLOW_THRESHOLD_PX;
}

function scrollTranscriptIfFollowing() {
  if (state.transcriptFollowing && el.transcript) {
    el.transcript.scrollTop = el.transcript.scrollHeight;
  }
}

function setEndConfirming(confirming) {
  const active = Boolean(confirming) && state.joined && (state.sessionState === "live" || state.sessionState === "paused");
  state.endConfirming = active;
  if (el.endConfirmGroup) el.endConfirmGroup.hidden = !active;
  el.endBtn?.setAttribute?.("aria-expanded", String(active));
}

function renderTranslationPreview() {
  if (!el.translationPreviewList) return;
  clearElement(el.translationPreviewList);
  const langs = [...state.activeLangs].filter((code) => (state.translationPreviews.get(code)?.length || 0) > 0);
  if (langs.length === 0) {
    const empty = document.createElement("p");
    empty.className = "preview-empty";
    empty.textContent = "生徒が参加して字幕が配信されると、ここに直近の訳文が表示されます。";
    el.translationPreviewList.appendChild(empty);
    return;
  }
  langs.sort();
  for (const lang of langs) {
    const box = document.createElement("div");
    box.className = "preview-lang";
    box.dataset.lang = lang;

    const head = document.createElement("div");
    head.className = "preview-lang-head";
    const label = state.languageLabels.get(lang);
    head.textContent = label ? `${label} (${lang})` : lang;
    box.appendChild(head);

    const list = document.createElement("ul");
    list.className = "preview-items";
    for (const item of state.translationPreviews.get(lang) || []) {
      const li = document.createElement("li");
      li.className = item.untranslated ? "preview-item untranslated" : "preview-item";
      li.lang = item.untranslated ? "ja" : lang;
      li.textContent = `#${item.seq} ${item.text}`;
      list.appendChild(li);
    }
    box.appendChild(list);
    el.translationPreviewList.appendChild(box);
  }
}

function recordTranslationPreview(msg) {
  if (!msg || !msg.lang) return;
  state.activeLangs.add(msg.lang);
  const existing = state.translationPreviews.get(msg.lang) || [];
  const next = existing.filter((item) => item.seq !== msg.seq);
  next.push({
    seq: msg.seq,
    text: msg.text || "",
    untranslated: Boolean(msg.untranslated),
  });
  while (next.length > PREVIEW_MAX_ITEMS) next.shift();
  state.translationPreviews.set(msg.lang, next);
  renderTranslationPreview();
}

function clearTranslationPreview() {
  state.translationPreviews.clear();
  renderTranslationPreview();
}

function applyInferenceState(inferenceState) {
  if (el.inferenceWarning) el.inferenceWarning.hidden = inferenceState !== "repreparing";
}

function maybeResetLesson(lessonId) {
  if (!lessonId) return;
  if (state.lessonId && state.lessonId !== lessonId) {
    clearTranscript();
    clearPartial();
    clearTranslationPreview();
  }
  state.lessonId = lessonId;
}

const STATE_LABELS = {
  idle: "未開始",
  live: "配信中",
  paused: "一時停止中",
  ended: "終了",
  disconnected: "サーバーとの接続が切れました",
};

// ページの状態は body[data-state] の1属性だけで持つ。帯の色・記号・区画の表示は CSS が決める
function setPageState(key, label = STATE_LABELS[key] || key) {
  document.body.dataset.state = key;
  el.sessionState.textContent = label;
}

function renderLocalTeacherCode(revealed) {
  el.localTeacherCode.textContent = revealed ? state.localTeacherCode : TEACHER_CODE_MASK;
  el.toggleLocalTeacherCode.textContent = revealed ? "先生コードを隠す" : "先生コードを表示";
}

function setLocalTeacherCode(code = null) {
  if (code === state.localTeacherCode) return;
  state.localTeacherCode = code;
  el.localTeacherCodePanel.hidden = !code;
  renderLocalTeacherCode(false);
}

async function fetchWithTimeout(url, options = {}, timeoutMs = 12000) {
  if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
    return fetch(url, { ...options, signal: AbortSignal.timeout(timeoutMs) });
  }
  if (typeof AbortController === "function") {
    const controller = new AbortController();
    const timerId = setTimeout(() => controller.abort(), timeoutMs);
    try {
      return await fetch(url, { ...options, signal: controller.signal });
    } finally {
      clearTimeout(timerId);
    }
  }
  return fetch(url, options);
}

function applyCertWarning(message) {
  if (!el.certWarning) return;
  const text = typeof message === "string" ? message.trim() : "";
  el.certWarning.textContent = text;
  el.certWarning.hidden = !text;
}

function applyJoinInfo(code, joinUrl, studentUrl = null) {
  if (typeof joinUrl === "string" && joinUrl && el.joinUrl.textContent !== joinUrl) {
    el.qr.textContent = "";
    new QRCode(el.qr, { text: joinUrl, width: 200, height: 200 });
    el.joinUrl.textContent = joinUrl;
  }
  if (typeof code === "string" && code && el.joinCode.textContent !== code) {
    el.joinCode.textContent = code;
    el.joinCodeLive.textContent = code; // 開始後に遅れて来る生徒のため
  }
  if ((typeof code === "string" && code) || (typeof joinUrl === "string" && joinUrl)) {
    state.hasJoinInfo = true;
    state.displayedStudentUrl = studentUrl;
  }
}

async function refreshJoinInfo() {
  try {
    const res = await fetchWithTimeout("/api/teacher-info", { cache: "no-store" }, 12000);
    const info = await res.json();
    if (!res.ok) {
      throw new Error(res.status === 503 ? info.detail :
        "先生ページはサーバーPCの起動案内にあるURLで開いてください。");
    }
    applyCertWarning(info.cert_warning);
    if (Array.isArray(info.languages)) {
      state.languageLabels.clear();
      for (const item of info.languages) {
        if (item && item.code) state.languageLabels.set(item.code, item.label || item.code);
      }
    }
    if (info.code || info.join_url) {
      applyJoinInfo(info.code, info.join_url);
    } else if (state.joined && state.studentJoinCode && info.student_url &&
               info.student_url !== state.displayedStudentUrl) {
      const url = new URL(info.student_url);
      url.searchParams.set("code", state.studentJoinCode);
      applyJoinInfo(state.studentJoinCode, url.href, info.student_url);
    }
    setLocalTeacherCode(info.teacher_code);
    el.networkError.hidden = true;
    return info;
  } catch (err) {
    if (!state.hasJoinInfo) {
      setLocalTeacherCode();
      el.qr.textContent = "";
      el.joinUrl.textContent = "";
      el.joinCode.textContent = "";
      el.joinCodeLive.textContent = "----";
    }
    el.networkError.textContent = err.message || "接続先を確認できません。サーバーを確認してください。";
    el.networkError.hidden = false;
    return null;
  }
}

async function monitorJoinInfo() {
  await refreshJoinInfo();
  setTimeout(monitorJoinInfo, 5000);
}

async function bootstrapConnection() {
  const info = await refreshJoinInfo();
  if (!info) {
    setTimeout(bootstrapConnection, 2000);
    return;
  }
  setTimeout(monitorJoinInfo, 5000);
  if (info.teacher_code) connect(info.teacher_code);
  else showTeacherJoinForm();
}

function showTeacherJoinForm(message = "") {
  el.teacherJoinError.textContent = message;
  el.teacherJoinError.hidden = !message;
  el.teacherCode.disabled = false;
  el.teacherJoinBtn.disabled = false;
  el.teacherJoinForm.hidden = false;
}

async function init() {
  el.toggleLocalTeacherCode.addEventListener("click", () => {
    if (state.localTeacherCode) {
      renderLocalTeacherCode(el.localTeacherCode.textContent === TEACHER_CODE_MASK);
    }
  });
  el.teacherJoinForm.addEventListener("submit", (ev) => {
    ev.preventDefault();
    if (state.ws) return;
    const code = el.teacherCode.value;
    if (!/^[0-9]{6}$/.test(code)) {
      showTeacherJoinForm("先生コードを半角数字6桁で入力してください。");
      return;
    }
    el.teacherCode.disabled = true;
    el.teacherJoinBtn.disabled = true;
    el.teacherJoinError.hidden = true;
    connect(code);
  });

  el.startBtn.addEventListener("click", async () => {
    if (state.startPending) return;
    setEndConfirming(false);
    const session = state.sessionState;
    const ws = state.ws;
    const pending = microphone.ensureReady();
    state.startPending = pending;
    setButtons();
    try {
      await pending;
      if (state.startPending !== pending) return;
      if (session !== "live" && state.sessionState === session && state.ws === ws) {
        sendControl("start");
      }
    } catch (err) {
      if (state.startPending === pending) {
        el.micStatus.textContent = `マイクを取得できませんでした: ${err.message}`;
      }
    } finally {
      if (state.startPending === pending) {
        state.startPending = null;
        setButtons();
      }
    }
  });
  el.pauseBtn.addEventListener("click", () => {
    setEndConfirming(false);
    sendControl("pause");
  });
  el.endBtn.addEventListener("click", () => {
    if (state.sessionState === "ended" && state.recordingSaveError) {
      sendControl("end");
      return;
    }
    if (state.sessionState === "live" || state.sessionState === "paused") {
      setEndConfirming(!state.endConfirming);
    }
  });
  el.endConfirmBtn?.addEventListener("click", () => {
    setEndConfirming(false);
    sendControl("end");
  });
  el.endCancelBtn?.addEventListener("click", () => setEndConfirming(false));
  if (typeof document.addEventListener === "function") {
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && state.endConfirming) setEndConfirming(false);
    });
  }
  if (typeof el.transcript?.addEventListener === "function") {
    el.transcript.addEventListener(
      "scroll",
      () => {
        state.transcriptFollowing = isTranscriptAtBottom();
      },
      { passive: true },
    );
  }
  el.recordToggle.addEventListener("change", () => {
    if (state.joined && state.ws.readyState === WebSocket.OPEN) {
      sendAfterAudio({ type: "recording", on: el.recordToggle.checked });
    }
  });

  microphone.watchDevices();
  await bootstrapConnection();
}

function applyRecording(on) {
  el.recordIndicator.hidden = !on;
  el.recordToggle.checked = on; // サーバーの状態を正とする
}

function teacherReplaced() {
  state.acceptedTeacherCode = null;
  state.teacherSession = null;
  clearPartial();
  const message = "別のタブ・端末で先生ページが接続されたため、この接続は終了しました。";
  setPageState("disconnected", message);
  el.pageError.textContent = message;
  el.pageError.hidden = false;
}

function connect(code, teacherSession = null) {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  state.ws = ws;
  ws.addEventListener("open", () => {
    if (state.ws !== ws) return;
    const join = { type: "join", role: "teacher", code };
    if (teacherSession) join.teacher_session = teacherSession;
    ws.send(JSON.stringify(join));
  });
  ws.addEventListener("message", (ev) => {
    if (state.ws !== ws) return;
    const msg = JSON.parse(ev.data);
    if (state.joined || msg.type === "joined" || msg.type === "join_rejected") {
      handleMessage(msg, ws, code);
    }
  });
  ws.addEventListener("close", (ev) => {
    if (state.ws !== ws) return;
    clearAudioQueue();
    state.ws = null;
    state.joined = false;
    state.studentJoinCode = null;
    state.displayedStudentUrl = null;
    if (ev.code === 4000 || state.stopPending) releaseMicrophone();
    else microphone.disconnect();
    state.stopPending = null;
    setEndConfirming(false);
    applyInferenceState("ready");
    setButtons();
    if (ev.code === 4000) {
      // 後勝ち接続に置き換えられた（E-08）。再接続すると互いにキックし合うので止まる
      teacherReplaced();
      return;
    }
    if (!state.acceptedTeacherCode) {
      showTeacherJoinForm("サーバーに接続できませんでした。接続先を確認してやり直してください。");
      return;
    }
    setPageState("disconnected", "サーバーとの接続が切れました。再接続中…");
    setTimeout(() => {
      if (!state.ws && state.acceptedTeacherCode) connect(state.acceptedTeacherCode, state.teacherSession);
    }, 2000);
  });
}

function handleMessage(msg, ws, code) {
  switch (msg.type) {
    case "joined":
      state.acceptedTeacherCode = code;
      state.studentJoinCode = msg.join_code || null;
      state.teacherSession = msg.teacher_session || null;
      state.joined = true;
      el.teacherCode.value = "";
      el.teacherJoinForm.hidden = true;
      if (msg.join_code || msg.join_url) {
        applyJoinInfo(msg.join_code, msg.join_url);
      }
      if (Array.isArray(msg.languages)) {
        state.languageLabels.clear();
        for (const item of msg.languages) {
          if (item && item.code) state.languageLabels.set(item.code, item.label || item.code);
        }
      }
      maybeResetLesson(msg.lesson_id);
      if (msg.recording_save_error !== undefined) {
        applyRecordingSaveError(msg.recording_save_error);
      }
      applySessionState(msg.session_state);
      applyRecording(msg.recording);
      applyInferenceState(msg.inference_state);
      break;
    case "inference_status":
      applyInferenceState(msg.state);
      break;
    case "join_rejected":
      if (state.acceptedTeacherCode) setPageState("disconnected");
      state.acceptedTeacherCode = null;
      state.teacherSession = null;
      state.ws = null;
      releaseMicrophone();
      ws.close();
      if (msg.reason === "replaced") {
        teacherReplaced();
        break;
      }
      showTeacherJoinForm(msg.reason === "rate_limited"
        ? "参加を一時的に制限しています。しばらく待ってからやり直してください。"
        : "先生コードが違います。サーバーPCの起動案内を確認してください。");
      break;
    case "recording":
      applyRecording(msg.on);
      break;
    case "session":
      maybeResetLesson(msg.lesson_id);
      applySessionState(msg.state);
      break;
    case "asr_final": {
      const li = document.createElement("li");
      li.textContent = `#${msg.seq} ${msg.ja}`;
      el.transcript.appendChild(li);
      while (el.transcript.children.length > 50) el.transcript.firstChild.remove();
      scrollTranscriptIfFollowing();
      clearPartial(msg.turn_id); // 暫定行を確定カードで置き換える（#29）
      el.silenceWarning.hidden = true; // 発話が届いた＝マイクは生きている
      break;
    }
    case "translation_preview":
      recordTranslationPreview(msg);
      break;
    case "turn.partial":
      showPartial(msg);
      scrollTranscriptIfFollowing();
      break;
    case "speaking":
      // 発話が途切れた。確定しなかった partial（幻覚破棄など）が残らないようにする
      if (!msg.on) clearPartial();
      break;
    case "stats":
      applyStats(msg);
      break;
    case "error":
      if (msg.code === "mic_silent") {
        el.silenceWarning.textContent = msg.message;
        el.silenceWarning.hidden = false;
      } else if (msg.code === "recording_save_failed") {
        applyRecordingSaveError(msg.message);
        setButtons();
      } else {
        el.micStatus.textContent = `サーバーからの警告: ${msg.message}`;
      }
      break;
  }
}

function applyStats(msg) {
  el.statStudents.textContent = String(msg.students);
  const langs = Object.entries(msg.langs);
  el.statLangs.textContent = langs.length
    ? langs.map(([code, n]) => `${code}: ${n}`).join(" / ")
    : "—";
  state.activeLangs = new Set(langs.filter(([, n]) => n > 0).map(([code]) => code));
  renderTranslationPreview();
  el.statDelay.textContent = String(msg.median_delay_ms);
  el.delayCell.classList.toggle("slow", Boolean(msg.overloaded) || msg.median_delay_ms >= DELAY_NOTICE_MS);
  // 遅延の内訳（#30）。「音声待ち」と「処理中」は必ず分けて出す:
  // 合算（audio_queue_seconds）だけを見せると、1発話が長いだけの状態を
  // 滞留と誤読させる（#25・#29 で二度確認された読み間違い）
  el.statAsrWait.textContent = (msg.asr_wait_seconds ?? 0).toFixed(1);
  el.statAsrActive.textContent = (msg.asr_active_seconds ?? 0).toFixed(1);
  el.statAsrMs.textContent = String(msg.median_asr_ms ?? 0);
  el.statMtQueue.textContent = String(msg.mt_queue_depth ?? 0);
  el.statMtMs.textContent = String(msg.median_mt_ms ?? 0);
  // 発話をまたぐ翻訳キャッシュ（#26）。件数も出す（率だけだと母数が見えない）
  const hits = msg.mt_cache_hits ?? 0;
  const rate = Math.round((msg.mt_cache_hit_rate ?? 0) * 100);
  el.statCache.textContent = hits ? `${rate}% (${hits}件節約)` : "—";
  el.overloadWarning.hidden = !msg.overloaded;
}

function applySessionState(s) {
  const prevState = state.sessionState;
  if (s === "ended" || s === "idle" || (s === "paused" && state.stopPending === "pause")) {
    state.stopPending = null;
  }
  if (s === "live" && prevState !== "live") {
    clearAudioQueue();
    microphone.resetCapture();
    microphone.resetRecoveryBudget();
  }
  state.sessionState = s;
  if (s !== prevState) {
    setEndConfirming(false);
  }
  if (s !== "ended") {
    clearRecordingSaveWarning();
    state.recordingSaveError = null;
  }
  setPageState(s);
  if (s !== "live") {
    clearAudioQueue();
    el.silenceWarning.hidden = true;
    el.overloadWarning.hidden = true;
    el.delayCell.classList.remove("slow");
    clearPartial(); // 一時停止・終了で暫定行を残さない（#29）
  }
  if (s === "ended") {
    releaseMicrophone();
  }
  if (s !== "live" && s !== "paused") {
    setEndConfirming(false);
  }
  setButtons();
}

function setButtons() {
  const connected = state.joined;
  const stopping = state.stopPending !== null;
  const s = state.sessionState;
  const recoverMic = s === "live" && !stopping && !microphone.isReady();
  el.startBtn.textContent = recoverMic ? "マイクを再開" : s === "paused" ? "再開" : "開始";
  el.startBtn.disabled = !connected || stopping || Boolean(state.startPending) || (s === "live" && !recoverMic);
  el.pauseBtn.disabled = !connected || stopping || s !== "live";
  el.endBtn.disabled = !connected || state.stopPending === "end" ||
    (s !== "live" && s !== "paused" && !state.recordingSaveError);
  if (el.endBtn.disabled) setEndConfirming(false);
  el.recordToggle.disabled = !connected || stopping;
}

function clearRecordingSaveWarning() {
  if (el.recordingWarning) {
    el.recordingWarning.textContent = "";
    el.recordingWarning.hidden = true;
  }
}

function applyRecordingSaveError(message) {
  if (message === null) {
    clearRecordingSaveWarning();
    state.recordingSaveError = null;
  } else {
    const text = `サーバーからの警告: ${message}`;
    if (el.recordingWarning) {
      el.recordingWarning.textContent = text;
      el.recordingWarning.hidden = false;
    }
    state.recordingSaveError = text;
  }
}

function sendControl(action) {
  if (state.joined && state.ws.readyState === WebSocket.OPEN) {
    if (action === "end") clearRecordingSaveWarning();
    if (action !== "start" && state.sessionState !== "ended") {
      state.stopPending = action;
      if (action === "end") releaseMicrophone();
      setButtons();
    }
    sendAfterAudio({ type: "control", action });
  }
}

function resetMicMeter() {
  if (el.micMeterBar?.style) el.micMeterBar.style.transform = "scaleX(0)";
  el.micMeterBar?.classList?.toggle?.("silent", true);
}

function updateMicMeter(buffer) {
  const samples = new Int16Array(buffer);
  let sumSq = 0;
  for (let i = 0; i < samples.length; i++) sumSq += samples[i] * samples[i];
  const rms = Math.sqrt(sumSq / samples.length);
  const level = Math.min(1, rms / MIC_LEVEL_FULL_SCALE);
  if (el.micMeterBar?.style) el.micMeterBar.style.transform = `scaleX(${level.toFixed(3)})`;
  el.micMeterBar?.classList?.toggle?.("silent", level < 0.02);
}

const micNoticeSlots = { live: "", congestion: "", device: "" };

function setMicNoticeSlot(slot, text) {
  micNoticeSlots[slot] = text;
  const message = micNoticeSlots.live || micNoticeSlots.congestion || micNoticeSlots.device;
  el.micNotice.textContent = message;
  el.micNotice.hidden = !message;
}

function releaseMicrophone() {
  state.startPending = null;
  microphone.release();
}

function createMicrophone({ micSelect, micPreset, micStatus }, onReadinessChange, onPcm, session) {
  const isLive = () => session() === "live";
  const STORAGE_MIC_DEVICE = "lb_mic_device_id";
  const STORAGE_MIC_PRESET = "lb_mic_preset";
  let micReady = false;
  let audioCtx = null;
  let audioMute = null;
  let workletNode = null;
  let micSource = null;
  let micStream = null;
  let micDeviceId = ""; // 空文字 = 既定のマイク
  let micPresetKey = DEFAULT_MIC_PRESET;
  let micRequest = null;
  let autoRecoverPromise = null;
  let autoRecoverAttempts = 0;
  let lastAutoRecoverAt = 0;
  let lastAutoRecoverFailed = false;
  let trackMuted = false;

  // ---- マイク選択（#30。再読み込み後も保持する: 生徒側 F-06 と同じ作法） ----
  // localStorage はプライベートブラウズ等で例外を投げるため保護する
  // （ここで初期化が死ぬと配信そのものが始められなくなる）

  function storageGet(key) {
    try {
      return localStorage.getItem(key);
    } catch {
      return null;
    }
  }

  function storageSet(key, value) {
    try {
      localStorage.setItem(key, value);
    } catch {
      /* 保存できなくても選択そのものは効く */
    }
  }

  function resolvePresetKey(value) {
    return Object.prototype.hasOwnProperty.call(MIC_PRESETS, value) ? value : DEFAULT_MIC_PRESET;
  }

  function showMicNotice(text) {
    setMicNoticeSlot("device", text);
  }

  function showLiveNotice(text) {
    setMicNoticeSlot("live", text);
  }

  function resetRecoveryBudget() {
    autoRecoverAttempts = 0;
    lastAutoRecoverAt = 0;
    lastAutoRecoverFailed = false;
  }

  function detachTrackListeners(stream) {
    for (const track of stream.getTracks()) {
      track.onended = null;
      track.onmute = null;
      track.onunmute = null;
    }
  }

  /** 入力デバイスを列挙して select を埋める。
   *
   * 権限取得前はブラウザが label を空文字で返す（deviceId も出さないことがある）ので、
   * **label が1つでも取れているか**を「許可済み」の判定に使う。未許可のうちは
   * 一覧を出しても意味のある選択ができないため select を無効のままにする。
   */
  async function refreshMicList() {
    let devices = [];
    try {
      devices = await navigator.mediaDevices.enumerateDevices();
    } catch {
      return; // 列挙できない環境では既定のマイクのまま動かす
    }
    if (micRequest?.result === null) return;
    const inputs = devices.filter((d) => d.kind === "audioinput");
    const granted = inputs.some((d) => d.label);
    micSelect.textContent = "";
    micSelect.appendChild(new Option("既定のマイク", ""));
    for (const d of inputs) {
      if (!d.deviceId || d.deviceId === "default") continue; // 先頭の既定項目と重複する
      micSelect.appendChild(new Option(d.label || "マイク", d.deviceId));
    }
    micSelect.disabled = !granted;
    if (!granted) {
      micSelect.value = "";
      return;
    }
    // 保存された選択を復元する。見つからなければ既定へ落とすが、**黙って落とさない** —
    // ピンマイクのつもりで内蔵マイクが使われるのが、この機能で一番まずい失敗
    const wanted = micDeviceId;
    const found = wanted === "" || inputs.some((d) => d.deviceId === wanted);
    micSelect.value = found ? wanted : "";
    if (!found) {
      micDeviceId = "";
      storageSet(STORAGE_MIC_DEVICE, "");
      showMicNotice("前回選んだマイクが見つかりません。既定のマイクを使います。");
    }
  }

  /** 指定デバイスのマイクストリームを取る（グラフには触らない）。 */
  function getMicStream(deviceId, presetKey) {
    const preset = MIC_PRESETS[presetKey] || MIC_PRESETS[DEFAULT_MIC_PRESET];
    const audio = {
      channelCount: 1,
      echoCancellation: preset.echoCancellation,
      noiseSuppression: preset.noiseSuppression,
      autoGainControl: preset.autoGainControl,
    };
    // exact にするのは、開けなかったときに例外にしたいから。制約を緩めると
    // ブラウザが黙って別のマイクを選び、先生は気付けない
    if (deviceId) audio.deviceId = { exact: deviceId };
    return navigator.mediaDevices.getUserMedia({ audio });
  }

  function createAudioContext() {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    try {
      return new AudioCtx({ sampleRate: 16000 });
    } catch {
      return new AudioCtx();
    }
  }

  function handleTrackEnded() {
    onReadinessChange();
    if (!isLive() || !micReady) return;
    showLiveNotice("マイクが切断されました。自動再開を試行しています…");
    void attemptAutoRecover();
  }

  function handleTrackMute() {
    trackMuted = true;
    onReadinessChange();
    if (!isLive() || !micReady) return;
    showLiveNotice("マイクがミュートになりました。端末やマイクのミュート設定を確認してください。");
    if (!hasLiveMic() || (audioCtx && audioCtx.state !== "running")) {
      void attemptAutoRecover();
    }
  }

  function handleTrackUnmute() {
    trackMuted = false;
    onReadinessChange();
    if (isReady()) {
      showLiveNotice("");
    }
  }

  function handleContextStateChange(ctx) {
    onReadinessChange();
    if (ctx !== audioCtx || !isLive() || !micReady) return;
    if (ctx.state !== "running") {
      showLiveNotice("音声入力が停止しました。自動再開を試行しています…");
      void attemptAutoRecover();
    } else if (hasLiveMic() && !trackMuted) {
      resetRecoveryBudget();
      showLiveNotice("");
    }
  }

  function handleVisibilityChange() {
    if (document.visibilityState !== "visible") return;
    onReadinessChange();
    if (!isLive() || !micReady || isReady()) return;
    showLiveNotice("音声入力が停止しました。自動再開を試行しています…");
    void attemptAutoRecover();
  }

  async function attemptAutoRecover() {
    if (!isLive() || !micReady) return false;
    if (autoRecoverPromise) return autoRecoverPromise;
    const now = Date.now();
    if (lastAutoRecoverAt > 0 && now - lastAutoRecoverAt >= AUTO_RECOVER_COOLDOWN_MS * 5) {
      resetRecoveryBudget();
    }
    if (
      autoRecoverAttempts >= AUTO_RECOVER_MAX_ATTEMPTS ||
      (lastAutoRecoverFailed && now - lastAutoRecoverAt < AUTO_RECOVER_COOLDOWN_MS)
    ) {
      showLiveNotice("マイクの自動再開に失敗しました。「マイクを再開」を押してください。");
      onReadinessChange();
      return false;
    }
    autoRecoverAttempts++;
    lastAutoRecoverAt = now;
    const targetCtx = audioCtx;
    autoRecoverPromise = (async () => {
      try {
        if (targetCtx && targetCtx.state !== "running") {
          await targetCtx.resume();
        }
        if (targetCtx !== audioCtx || !isLive() || !micReady) return false;
        if (!hasLiveMic()) {
          const pending = micRequest?.result === null ? micRequest : requestMic("recover", micDeviceId);
          const outcome = await pending.done;
          if (outcome.status === "superseded") return false;
          if (outcome.status !== "ready") {
            throw outcome.error || new Error("microphone recover failed");
          }
        }
        if (!isReady()) {
          throw new Error("microphone still not ready");
        }
        lastAutoRecoverFailed = false;
        if (!trackMuted) {
          showLiveNotice("");
        }
        onReadinessChange();
        return true;
      } catch {
        if (targetCtx !== audioCtx || !isLive()) return false;
        lastAutoRecoverFailed = true;
        showLiveNotice("マイクの自動再開に失敗しました。「マイクを再開」を押してください。");
        onReadinessChange();
        return false;
      } finally {
        if (targetCtx === audioCtx) autoRecoverPromise = null;
      }
    })();
    return autoRecoverPromise;
  }

  /** 取得済みのストリームをワークレットへつなぎ替える。
   *
   * 「新しい source を connect → 旧 source を disconnect → 旧 track を stop」の順で行う。
   * `getUserMedia` の await はこの前に済んでいて、その間は旧マイクが生きたままなので、
   * 切替で無音の穴を作らない。
   * マイクの切替では `AudioContext` と現在の `AudioWorkletNode` を使い回す。
   */
  function attachStream(stream, deviceId, presetKey) {
    const source = audioCtx.createMediaStreamSource(stream);
    source.connect(workletNode);
    if (micSource) micSource.disconnect();
    if (micStream && micStream !== stream) {
      detachTrackListeners(micStream);
      micStream.getTracks().forEach((t) => t.stop());
    }
    micSource = source;
    micStream = stream;
    micDeviceId = deviceId;
    micPresetKey = presetKey;
    trackMuted = false;
    for (const track of stream.getAudioTracks()) {
      track.onended = handleTrackEnded;
      track.onmute = handleTrackMute;
      track.onunmute = handleTrackUnmute;
    }
    onReadinessChange();
    storageSet(STORAGE_MIC_DEVICE, deviceId);
    storageSet(STORAGE_MIC_PRESET, presetKey);
  }

  /** select の操作。失敗したら選択を元へ戻し、理由を出す。 */
  async function onMicSelected() {
    const wanted = micSelect.value;
    if (!micReady) {
      // 時限の合間は選択だけを更新し、次の開始操作までマイクを開かない。
      micDeviceId = wanted;
      storageSet(STORAGE_MIC_DEVICE, wanted);
      return;
    }
    if (wanted === micDeviceId && micRequest?.result !== null) return;
    const preset = micRequest?.result === null ? micRequest.presetKey : micPresetKey;
    await requestMic("select", wanted, preset).done;
  }

  async function onMicPresetChanged() {
    const wanted = resolvePresetKey(micPreset.value);
    micPreset.value = wanted;
    if (!micReady) {
      micPresetKey = wanted;
      storageSet(STORAGE_MIC_PRESET, wanted);
      return;
    }
    if (wanted === micPresetKey && micRequest?.result !== null) return;
    const device = micRequest?.result === null ? micRequest.deviceId : micDeviceId;
    await requestMic("preset", device, wanted).done;
  }

  function hasLiveMic() {
    return Boolean(micStream) && micStream.getAudioTracks().some((track) => track.readyState === "live");
  }

  async function initializeCapture(stream) {
    // 初期化の途中で終了しても release が両方を解放できるよう、待つ前に登録する。
    micStream = stream;
    const ctx = createAudioContext();
    audioCtx = ctx;
    await ctx.resume();
    if (audioCtx !== ctx) return;
    await ctx.audioWorklet.addModule("/static/audio-worklet.js");
    if (audioCtx !== ctx) return;
    audioMute = ctx.createGain();
    audioMute.gain.value = 0;
    audioMute.connect(ctx.destination);
    ctx.onstatechange = () => handleContextStateChange(ctx);
    replaceAudioWorklet();
  }

  function restorePendingSelection() {
    if (micRequest?.result === null) {
      micSelect.value = micDeviceId;
      if (micPreset) micPreset.value = micPresetKey;
    }
  }

  function cancelMicRequest(reason) {
    if (reason !== "replace") restorePendingSelection();
    if (reason === "interrupt" && micRequest?.result === null && micRequest.intent !== "recover") {
      showMicNotice("切り替えを中止しました。前のマイクと集音モードに戻しました。");
    }
    micRequest?.settle({ status: "superseded" });
    micRequest = null;
  }

  function requestMic(intent, deviceId, presetKey = micPresetKey) {
    const requestedWhileConnected = Boolean(session());
    cancelMicRequest("replace");
    // 初期化中だけ、取得条件と表示が食い違わないよう選択を固定する。
    const opening = !micReady;
    const wasDisabled = micSelect.disabled;
    if (opening) {
      micSelect.disabled = true;
      if (micPreset) micPreset.disabled = true;
    }
    let resolve;
    const request = {
      // 機器とモードを1組で引き継ぎ、接続できた組だけを保存する。
      intent,
      deviceId,
      presetKey,
      result: null,
      done: new Promise((done) => { resolve = done; }),
      settle(result) {
        if (this.result !== null) return;
        this.result = result;
        if (opening) {
          micSelect.disabled = wasDisabled;
          if (micPreset) micPreset.disabled = false;
        }
        resolve(result);
      },
    };
    micRequest = request;
    (async () => {
      let stream;
      let acquiredId = deviceId;
      let notice = "";
      try {
        try {
          stream = await getMicStream(acquiredId, presetKey);
        } catch (err) {
          if (micRequest !== request) return;
          if (intent !== "recover" || !acquiredId) throw err;
          if (!session()) throw err;
          stream = await getMicStream("", presetKey);
          acquiredId = "";
          notice = "前回選んだマイクを使えませんでした。既定のマイクを使います。";
        }
        if (micRequest === request && requestedWhileConnected && !session()) cancelMicRequest("interrupt");
        if (micRequest !== request) {
          stream.getTracks().forEach((track) => track.stop());
          return;
        }
        if (!micReady) {
          await initializeCapture(stream);
          if (micRequest !== request) return;
        }
        attachStream(stream, acquiredId, presetKey);
        if (!micReady) {
          micReady = true;
          resetRecoveryBudget();
          showLiveNotice("");
        }
        micSelect.value = acquiredId;
        showMicNotice(notice);
        micStatus.textContent = intent === "select"
          ? "マイクを切り替えました。"
          : intent === "preset"
            ? "集音モードを切り替えました。"
            : "マイク取得済み。";
        request.settle({ status: "ready" });
      } catch (error) {
        if (micRequest !== request) return;
        if (stream && stream !== micStream) {
          stream.getTracks().forEach((track) => track.stop());
        }
        restorePendingSelection();
        if (intent === "select") {
          showMicNotice(`このマイクを使えませんでした（${error.name}）。前のマイクのままです。`);
        } else if (intent === "preset") {
          showMicNotice(`集音モードを切り替えられませんでした（${error.name}）。前の設定のままです。`);
        }
        request.settle({ status: "failed", error });
        if (!micReady) release();
      }
      refreshMicList();
    })();
    return request;
  }

  function replaceAudioWorklet() {
    const previous = workletNode;
    const node = new AudioWorkletNode(audioCtx, "pcm16-downsampler");
    node.port.onmessage = (ev) => {
      if (workletNode !== node) return;
      onPcm(ev.data);
    };
    node.connect(audioMute);
    workletNode = node;
    if (micSource) {
      micSource.connect(node);
      if (previous) micSource.disconnect(previous);
    }
    if (previous) {
      previous.port.onmessage = null;
      previous.port.postMessage("stop");
      previous.port.close();
      previous.disconnect();
    }
  }

  function release() {
    if (micReady || micRequest) micStatus.textContent = "マイクを停止しました。";
    cancelMicRequest("release");
    micReady = false;
    autoRecoverPromise = null;
    resetRecoveryBudget();
    trackMuted = false;
    showLiveNotice("");
    if (micSource) {
      micSource.disconnect();
      micSource = null;
    }
    if (workletNode) {
      const node = workletNode;
      workletNode = null;
      node.port.onmessage = null;
      node.port.postMessage("stop");
      node.port.close?.();
      node.disconnect();
    }
    if (micStream) {
      const stream = micStream;
      micStream = null;
      detachTrackListeners(stream);
      stream.getTracks().forEach((track) => track.stop());
    }
    if (audioCtx) {
      const ctx = audioCtx;
      audioCtx = null;
      audioMute = null;
      ctx.onstatechange = null;
      const closing = ctx.close?.();
      if (closing?.catch) closing.catch(() => {});
    }
    resetMicMeter();
    onReadinessChange();
  }

  function recycleBuffer(buffer) {
    if (!workletNode || !micReady) return;
    if (!(buffer instanceof ArrayBuffer) || buffer.byteLength === 0) return;
    try {
      workletNode.port.postMessage(buffer, [buffer]);
    } catch {
      /* ワークレット切替・解放後は返却不要 */
    }
  }

  async function ensureReady() {
    const initialRequest = micRequest;
    const wasPending = initialRequest?.result === null;
    if (audioCtx && audioCtx.state !== "running") {
      const ctx = audioCtx;
      await audioCtx.resume();
      if (ctx !== audioCtx) return;
    }
    if (micReady) {
      let request = wasPending || micRequest !== initialRequest ? micRequest : null;
      if (!request && !hasLiveMic()) {
        request = requestMic("recover", micDeviceId);
      }
      while (request) {
        const result = await request.done;
        if (request !== micRequest) {
          request = micRequest;
          continue;
        }
        if (result.status === "failed" && !hasLiveMic()) throw result.error;
        break;
      }
      if (!isReady()) {
        throw new Error("音声入力を再開できませんでした。もう一度お試しください。");
      }
      resetRecoveryBudget();
      if (!trackMuted) showLiveNotice("");
      micStatus.textContent = "マイク取得済み。";
      return;
    }
    const initial = requestMic("recover", micDeviceId);
    const result = await initial.done;
    if (result.status === "failed") throw result.error;
  }

  function isReady() {
    return micReady && Boolean(audioCtx) && audioCtx.state === "running" && hasLiveMic();
  }

  function watchDevices() {
    // マイク選択（#30）。許可済みなら再読み込み直後から一覧が出る
    micDeviceId = storageGet(STORAGE_MIC_DEVICE) || "";
    micPresetKey = resolvePresetKey(storageGet(STORAGE_MIC_PRESET));
    if (micPreset) {
      micPreset.value = micPresetKey;
      micPreset.addEventListener("change", onMicPresetChanged);
    }
    micSelect.addEventListener("change", onMicSelected);
    document.addEventListener?.("visibilitychange", handleVisibilityChange);
    if (navigator.mediaDevices) {
      navigator.mediaDevices.addEventListener?.("devicechange", refreshMicList);
      refreshMicList();
    }
  }

  return {
    watchDevices,
    ensureReady,
    isReady,
    release,
    disconnect() {
      if (!micReady && micStream) release();
      else if (autoRecoverPromise) cancelMicRequest("interrupt");
    },
    recycleBuffer,
    resetRecoveryBudget,
    resetCapture() {
      if (workletNode) replaceAudioWorklet();
    },
  };
}

const microphone = createMicrophone(el, setButtons, handlePcm,
  () => state.joined && !state.stopPending ? state.sessionState : null);

const pendingAudioQueue = [];
let audioDrainTimer = null;
let audioDrainScheduled = false;
let congestionWarned = false;

function clearCongestionWarning() {
  if (!congestionWarned) return;
  congestionWarned = false;
  setMicNoticeSlot("congestion", "");
}

function clearAudioQueue() {
  if (audioDrainScheduled) {
    if (typeof clearTimeout === "function") clearTimeout(audioDrainTimer);
    audioDrainTimer = null;
    audioDrainScheduled = false;
  }
  while (pendingAudioQueue.length > 0) {
    microphone.recycleBuffer(pendingAudioQueue.shift().buffer);
  }
  clearCongestionWarning();
}

function sendAfterAudio(message) {
  const data = JSON.stringify(message);
  const last = pendingAudioQueue[pendingAudioQueue.length - 1];
  if (!last) {
    state.ws.send(data);
    return;
  }
  // 同じ音声の後で何度切り替えても、最後の記録設定と停止要求だけを残す。
  last[message.type] = data;
  flushAudioQueue();
}

function finishAudioChunk({ buffer, recording, control }) {
  microphone.recycleBuffer(buffer);
  if (recording) state.ws.send(recording);
  if (control) state.ws.send(control);
}

function scheduleAudioDrain() {
  if (audioDrainScheduled) return;
  audioDrainScheduled = true;
  audioDrainTimer = setTimeout(() => {
    audioDrainTimer = null;
    audioDrainScheduled = false;
    flushAudioQueue();
  }, WS_DRAIN_INTERVAL_MS);
}

function flushAudioQueue() {
  if (
    state.sessionState !== "live" ||
    !state.joined ||
    !state.ws ||
    state.ws.readyState !== WebSocket.OPEN
  ) {
    clearAudioQueue();
    return;
  }
  // 終了確定後は新しい音声が増えない。切断でタイマーが消える前に残りと終了指示を渡す。
  while (
    pendingAudioQueue.length > 0 &&
    (state.stopPending === "end" || (state.ws.bufferedAmount || 0) <= WS_BUFFERED_LIMIT_BYTES)
  ) {
    const chunk = pendingAudioQueue.shift();
    state.ws.send(chunk.buffer);
    finishAudioChunk(chunk);
  }
  if (pendingAudioQueue.length > 0) {
    scheduleAudioDrain();
  } else {
    clearCongestionWarning();
  }
}

function enqueueAudioChunk(buffer) {
  pendingAudioQueue.push({ buffer });
  flushAudioQueue();
  if (pendingAudioQueue.length > WS_SEND_QUEUE_MAX) {
    finishAudioChunk(pendingAudioQueue.shift());
    congestionWarned = true;
    setMicNoticeSlot("congestion", WS_CONGESTION_WARNING);
  }
}

function handlePcm(buffer) {
  updateMicMeter(buffer);
  if (
    state.sessionState === "live" &&
    !state.stopPending &&
    state.joined &&
    state.ws.readyState === WebSocket.OPEN
  ) {
    if (pendingAudioQueue.length > 0 || (state.ws.bufferedAmount || 0) > WS_BUFFERED_LIMIT_BYTES) {
      enqueueAudioChunk(buffer);
      return;
    }
    state.ws.send(buffer);
    microphone.recycleBuffer(buffer);
    return;
  }
  microphone.recycleBuffer(buffer);
}

init();
