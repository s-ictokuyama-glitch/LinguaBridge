// 生徒ページ: コード入力（QRクエリで自動入力）→ 言語選択 → 字幕カード表示
// UI文言は i18n.js（ja/en/zh）で選択言語に追従する（F-07）
"use strict";

const RETRY_BASE_MS = 1000;
const RETRY_MAX_MS = 15000;
const DELAY_NOTICE_MS = 5000; // これ以上遅れた字幕に「遅延中」を付す（E-05）
const FOLLOW_THRESHOLD_PX = 40; // 最下部からこの範囲内なら「追従中」とみなす
const STORAGE_FONT_SIZE = "lb_font_size";
const STORAGE_SHOW_JA = "lb_show_ja";

const state = {
  code: "",
  lang: null,
  prevLang: null,
  captionRecovery: new CaptionRecovery(),
  ws: null,
  joined: false,
  ended: false,
  languages: [],
  retryDelayMs: RETRY_BASE_MS,
  following: true, // 自動スクロール追従中か（上スクロールで停止、「最新へ」で復帰）
  bannerKey: "idle",
  lessonId: "",
};

const el = {
  joinScreen: document.getElementById("join-screen"),
  captionScreen: document.getElementById("caption-screen"),
  codeInput: document.getElementById("code-input"),
  langOptions: document.getElementById("lang-options"),
  joinBtn: document.getElementById("join-btn"),
  joinError: document.getElementById("join-error"),
  banner: document.getElementById("session-banner"),
  recordIndicator: document.getElementById("record-indicator"),
  speakingIndicator: document.getElementById("speaking-indicator"),
  inferenceBanner: document.getElementById("inference-banner"),
  langSelect: document.getElementById("lang-select"),
  cards: document.getElementById("cards"),
  jaToggle: document.getElementById("ja-toggle"),
  sizeButtons: document.getElementById("size-buttons"),
  latestBtn: document.getElementById("latest-btn"),
  settingsBtn: document.getElementById("settings-btn"),
  settingsSheet: document.getElementById("settings-sheet"),
  settingsBackdrop: document.getElementById("settings-backdrop"),
  settingsClose: document.getElementById("settings-close"),
  codeCells: document.querySelectorAll(".code-cells span"),
};

// 言語札の大きな記号。無ければコードの大文字にする
const LANG_MARKS = { en: "EN", zh: "中文", ja: "日本語" };

// ---- i18n ----

function t(key) {
  const dict = I18N[state.lang] || I18N.ja;
  return dict[key] || I18N.ja[key] || key;
}

function applyI18n() {
  // 言語選択前はHTMLの3言語併記テキストのまま（上書きしない）
  if (!state.lang) return;
  document.documentElement.lang = state.lang;
  for (const node of document.querySelectorAll("[data-i18n]")) {
    node.textContent = t(node.dataset.i18n);
  }
  setBanner(state.bannerKey);
}

const BANNER_KEYS = new Set(["idle", "live", "paused", "ended", "disconnected"]);

function setBanner(key) {
  state.bannerKey = key;
  el.banner.className = `band banner ${BANNER_KEYS.has(key) ? key : "idle"}`;
  el.banner.textContent = t(`banner_${key}`);
}

function applyInferenceState(inferenceState) {
  if (el.inferenceBanner) el.inferenceBanner.hidden = inferenceState !== "repreparing";
}

function maybeResetLesson(lessonId) {
  if (!lessonId) return;
  if (state.lessonId && state.lessonId !== lessonId) {
    state.captionRecovery.reset();
    el.cards.replaceChildren();
    setFollowing(true);
  }
  state.lessonId = lessonId;
}

// ---- 表示設定（再読み込み後も保持: F-06） ----
// localStorage はプライベートブラウズ等で例外を投げることがあるため保護する
// （初期化が途中で死ぬと設定UIやスクロール追従が無言で壊れる）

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
    /* 保存できなくても表示機能は生かす */
  }
}

function applyFontSize(size) {
  el.captionScreen.classList.remove("size-s", "size-m", "size-l");
  el.captionScreen.classList.add(`size-${size}`);
  for (const btn of el.sizeButtons.children) {
    btn.classList.toggle("selected", btn.dataset.size === size);
  }
  storageSet(STORAGE_FONT_SIZE, size);
}

function applyShowJa(on) {
  el.captionScreen.classList.toggle("hide-ja", !on);
  el.jaToggle.checked = on;
  storageSet(STORAGE_SHOW_JA, on ? "1" : "0");
}

// ---- 表示設定シート ----

function setSettingsOpen(open) {
  el.settingsSheet.hidden = !open;
  el.settingsBackdrop.hidden = !open;
  (open ? el.settingsSheet : el.settingsBtn).focus();
}

// ---- 自動スクロール追従 ----

function setFollowing(on) {
  state.following = on;
  el.latestBtn.hidden = on;
}

function scrollToLatest() {
  el.cards.scrollTop = el.cards.scrollHeight;
}

// 透明な入力欄の値を升目へ描き直す。次に入る升目には下線が出る
function drawCodeCells() {
  const value = el.codeInput.value.trim();
  el.codeCells.forEach((cell, i) => {
    cell.textContent = value[i] || "";
    cell.classList.toggle("next", i === value.length);
  });
}

function updateJoinButton() {
  const connecting = state.ws !== null;
  el.codeInput.disabled = connecting;
  el.langOptions.inert = connecting;
  el.joinBtn.disabled = connecting || !(el.codeInput.value.trim().length === 4 && state.lang);
}

async function init() {
  const params = new URLSearchParams(location.search);
  if (params.get("code")) el.codeInput.value = params.get("code");
  drawCodeCells();

  const res = await fetch("/api/config");
  const cfg = await res.json();
  state.languages = cfg.languages;
  for (const lang of cfg.languages) {
    const btn = document.createElement("button");
    const mark = document.createElement("b");
    mark.textContent = LANG_MARKS[lang.code] || lang.code.toUpperCase();
    const name = document.createElement("span");
    name.textContent = lang.label;
    btn.append(mark, name);
    btn.dataset.code = lang.code;
    btn.addEventListener("click", () => {
      state.lang = lang.code;
      for (const b of el.langOptions.children) b.classList.toggle("selected", b === btn);
      updateJoinButton();
      applyI18n(); // 参加画面の案内文・ボタンも選択言語に追従（F-07）
    });
    el.langOptions.appendChild(btn);

    const opt = document.createElement("option");
    opt.value = lang.code;
    opt.textContent = lang.label;
    el.langSelect.appendChild(opt);
  }

  el.codeInput.addEventListener("input", () => {
    drawCodeCells();
    updateJoinButton();
  });
  el.joinBtn.addEventListener("click", () => {
    state.code = el.codeInput.value.trim();
    el.joinError.hidden = true;
    connect(null);
  });
  el.langSelect.addEventListener("change", () => {
    state.prevLang = state.lang;
    state.lang = el.langSelect.value;
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ type: "set_lang", lang: state.lang }));
    }
    applyI18n();
  });

  applyFontSize(storageGet(STORAGE_FONT_SIZE) || "m");
  applyShowJa(storageGet(STORAGE_SHOW_JA) !== "0");
  el.jaToggle.addEventListener("change", () => applyShowJa(el.jaToggle.checked));
  for (const btn of el.sizeButtons.children) {
    btn.addEventListener("click", () => applyFontSize(btn.dataset.size));
  }

  el.settingsBtn.addEventListener("click", () => setSettingsOpen(true));
  el.settingsClose.addEventListener("click", () => setSettingsOpen(false));
  el.settingsBackdrop.addEventListener("click", () => setSettingsOpen(false));
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !el.settingsSheet.hidden) setSettingsOpen(false);
  });

  el.cards.addEventListener("scroll", () => {
    const atBottom =
      el.cards.scrollHeight - el.cards.scrollTop - el.cards.clientHeight < FOLLOW_THRESHOLD_PX;
    setFollowing(atBottom);
  });
  el.latestBtn.addEventListener("click", () => {
    scrollToLatest();
    setFollowing(true);
  });

  applyI18n();
}

function connect(lastSeq) {
  if (state.ws) return;
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  state.ws = ws;
  updateJoinButton();

  ws.addEventListener("open", () => {
    if (state.ws !== ws) return;
    const msg = { type: "join", role: "student", code: state.code, lang: state.lang };
    if (lastSeq !== null && lastSeq !== undefined) {
      msg.last_seq = lastSeq;
      if (state.lessonId) msg.lesson_id = state.lessonId;
    }
    ws.send(JSON.stringify(msg));
  });

  ws.addEventListener("message", (ev) => {
    if (state.ws === ws) handleMessage(JSON.parse(ev.data));
  });

  ws.addEventListener("close", () => {
    if (state.ws !== ws) return;
    state.ws = null;
    updateJoinButton();
    el.speakingIndicator.hidden = true; // 切断中に「発話中」を残さない（#29）
    applyInferenceState("ready");
    if (!state.joined || state.ended) return;
    setBanner("disconnected");
    // 指数バックオフ＋ジッタで自動再接続し、last_seq で欠落分を差分復元する（E-06）。
    // ジッタはAP瞬断復帰時に全端末が同時再接続するのを避けるため
    const jitter = 0.7 + Math.random() * 0.6;
    setTimeout(() => connect(state.captionRecovery.lastSeq), state.retryDelayMs * jitter);
    state.retryDelayMs = Math.min(state.retryDelayMs * 2, RETRY_MAX_MS);
  });
}

function handleMessage(msg) {
  switch (msg.type) {
    case "joined":
      state.joined = true;
      state.ended = msg.session_state === "ended";
      state.retryDelayMs = RETRY_BASE_MS; // 再接続成功でバックオフをリセット
      maybeResetLesson(msg.lesson_id);
      state.captionRecovery.applyHistoryFloor(msg.history_from);
      el.joinScreen.hidden = true;
      el.captionScreen.hidden = false;
      el.langSelect.value = state.lang;
      applyI18n();
      setBanner(msg.session_state);
      el.recordIndicator.hidden = !msg.recording;
      el.speakingIndicator.hidden = !msg.speaking; // 発話の途中で参加した場合（#29）
      applyInferenceState(msg.inference_state);
      break;
    case "inference_status":
      applyInferenceState(msg.state);
      break;
    case "recording":
      el.recordIndicator.hidden = !msg.on;
      break;
    case "speaking":
      // 先生の発話中インジケーター（#29）。日本語の原文は1文字も出さない
      el.speakingIndicator.hidden = !msg.on;
      break;
    case "join_rejected": {
      if (state.joined && msg.reason === "rate_limited") {
        // 再接続中の一時ブロック: 接続を切ってバックオフ再試行に任せる
        state.ws.close();
        break;
      }
      if (msg.reason === "bad_code") {
        state.lessonId = "";
        state.captionRecovery = new CaptionRecovery();
        el.cards.replaceChildren();
        setFollowing(true);
      }
      if (state.joined) {
        // 再接続中にコードが無効化された（サーバー再起動等）: 参加画面へ戻す
        state.joined = false;
        el.settingsSheet.hidden = true;
        el.settingsBackdrop.hidden = true;
        el.captionScreen.hidden = true;
        el.joinScreen.hidden = false;
      }
      el.joinError.textContent = t(`err_${msg.reason}`);
      el.joinError.hidden = false;
      const rejected = state.ws;
      state.ws = null;
      rejected.close();
      updateJoinButton();
      break;
    }
    case "caption": {
      const change = state.captionRecovery.accept(msg, state.lang);
      if (change) showCaption(msg, change);
      break;
    }
    case "session":
      maybeResetLesson(msg.lesson_id);
      state.ended = msg.state === "ended";
      if (msg.state !== "live") el.speakingIndicator.hidden = true; // 非liveで残さない（#29）
      setBanner(msg.state);
      break;
    case "error":
      // set_lang が拒否された場合は選択を元に戻す
      if (msg.code === "bad_lang" && state.prevLang) {
        state.lang = state.prevLang;
        el.langSelect.value = state.prevLang;
        applyI18n();
      }
      break;
  }
}

function makeUntranslatedTag() {
  const tag = document.createElement("span");
  tag.className = "untranslated-tag";
  tag.dataset.i18n = "untranslated_badge";
  tag.textContent = t("untranslated_badge");
  return tag;
}

function showCaption(msg, { kind, index }) {
  const ref = el.cards.children.item(index);
  const untranslated = Boolean(msg.untranslated);
  if (kind === "replace") {
    const text = ref.querySelector(".text");
    text.lang = untranslated ? "ja" : msg.lang;
    text.textContent = msg.text;
    ref.classList.toggle("untranslated", untranslated);
    const existingTag = ref.querySelector(".untranslated-tag");
    if (untranslated && !existingTag) {
      text.after(makeUntranslatedTag());
    } else if (!untranslated && existingTag) {
      existingTag.remove();
    }
    return;
  }
  const card = document.createElement("div");
  card.className = untranslated ? "card untranslated" : "card";
  card.dataset.seq = msg.seq;
  const text = document.createElement("p");
  text.className = "text";
  text.lang = untranslated ? "ja" : msg.lang;
  text.textContent = msg.text;
  card.append(text);
  if (untranslated) {
    card.append(makeUntranslatedTag());
  }
  if (msg.delay_ms >= DELAY_NOTICE_MS) {
    const tag = document.createElement("span");
    tag.className = "delay-tag";
    tag.dataset.i18n = "delayed"; // 言語変更時に applyI18n で追従させる
    tag.textContent = t("delayed");
    card.append(tag);
  }
  const ja = document.createElement("p");
  ja.className = "ja";
  ja.textContent = msg.ja;
  card.append(ja);
  const time = document.createElement("span");
  time.className = "time";
  time.textContent = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  card.append(time);
  const previousTop = !state.following && ref ? ref.getBoundingClientRect().top : null;
  el.cards.insertBefore(card, ref);
  if (state.following) {
    // 追従中のみ自動スクロール（上スクロールで停止、「最新へ」で復帰）
    scrollToLatest();
  } else if (previousTop !== null && previousTop <= el.cards.getBoundingClientRect().top) {
    // ブラウザーの自動補正後も残るずれだけを戻し、読んでいた行を同じ位置に保つ。
    el.cards.scrollTop += ref.getBoundingClientRect().top - previousTop;
  }
}

init();
