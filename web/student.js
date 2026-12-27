// 生徒ページ: コード入力（QRクエリで自動入力）→ 言語選択 → 字幕カード表示
// UI文言は i18n.js（ja/en/zh）で選択言語に追従する（F-07）
"use strict";

const RETRY_BASE_MS = 1000;
const RETRY_MAX_MS = 15000;
const DELAY_NOTICE_MS = 5000; // これ以上遅れた字幕に「遅延中」を付す（E-05）
const FOLLOW_THRESHOLD_PX = 40; // 最下部からこの範囲内なら「追従中」とみなす
const DOM_CAP = 90; // #cards 内の常時DOM上限（古い字幕はメモリ保持し必要に応じて展開）
const LOAD_OLDER_STEP = 50;
const TRANSLATING_TIMEOUT_MS = 12000;
const STORAGE_FONT_SIZE = "lb_font_size";
const STORAGE_SHOW_JA = "lb_show_ja";
const STORAGE_LANG = "lb_lang";
const STORAGE_THEME = "lb_theme";
const VALID_THEMES = new Set(["system", "light", "dark"]);
const FOCUSABLE_SELECTOR =
  'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])';

const state = {
  code: "",
  lang: null,
  prevLang: null,
  captionRecovery: new CaptionRecovery(),
  ws: null,
  joined: false,
  joinRejected: false,
  ended: false,
  sessionState: "idle",
  languages: [],
  retryDelayMs: RETRY_BASE_MS,
  retryTimerId: null,
  langChangedWhileDisconnected: false,
  following: true, // 自動スクロール追従中か（上スクロールで停止、「最新へ」で復帰）
  unreadCount: 0,
  visibleStart: 0,
  renderedCards: new Map(), // seq -> card element
  latestCard: null,
  renderRafId: null,
  scrollRafId: null,
  followRafId: null,
  preserveScrollOnNextRender: false,
  tailStage: "idle", // "idle" | "speaking" | "translating"
  translatingTimerId: null,
  bannerKey: "idle",
  lessonId: "",
};

const el = {
  joinScreen: document.getElementById("join-screen"),
  joinForm: document.getElementById("join-form"),
  captionScreen: document.getElementById("caption-screen"),
  codeInput: document.getElementById("code-input"),
  langOptions: document.getElementById("lang-options"),
  joinBtn: document.getElementById("join-btn"),
  joinError: document.getElementById("join-error"),
  banner: document.getElementById("session-banner"),
  recordIndicator: document.getElementById("record-indicator"),
  speakingIndicator: document.getElementById("speaking-indicator"),
  reconnectBtn: document.getElementById("reconnect-btn"),
  inferenceBanner: document.getElementById("inference-banner"),
  langSelect: document.getElementById("lang-select"),
  cards: document.getElementById("cards"),
  jaToggle: document.getElementById("ja-toggle"),
  sizeButtons: document.getElementById("size-buttons"),
  themeButtons: document.getElementById("theme-buttons"),
  latestBtn: document.getElementById("latest-btn"),
  settingsBtn: document.getElementById("settings-btn"),
  settingsSheet: document.getElementById("settings-sheet"),
  settingsBackdrop: document.getElementById("settings-backdrop"),
  settingsClose: document.getElementById("settings-close"),
  codeCells: document.querySelectorAll(".code-cells span"),
};

let loadOlderBtn = null;
let tailProgressEl = null;

// 言語札の大きな記号。無ければコードの大文字にする
const LANG_MARKS = {
  en: "EN",
  zh: "中文",
  "zh-tw": "繁體",
  ko: "한국",
  vi: "VI",
  es: "ES",
  pt: "PT",
  fr: "FR",
  de: "DE",
  id: "ID",
  th: "ไทย",
  fil: "FIL",
  my: "MY",
  ne: "NE",
  ru: "RU",
  ar: "AR",
  hi: "HI",
  it: "IT",
  tr: "TR",
  uk: "UK",
  ja: "日本語",
};

function safeClearTimeout(id) {
  if (id !== null && id !== undefined && typeof clearTimeout === "function") {
    clearTimeout(id);
  }
}

function safeCancelRaf(id) {
  if (id !== null && id !== undefined && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(id);
  }
}

// ---- i18n ----

function resolveI18nDict(lang) {
  if (!lang) return I18N.ja;
  if (I18N[lang]) return I18N[lang];
  const base = String(lang).toLowerCase().split("-")[0];
  return I18N[base] || I18N.en || I18N.ja;
}

function t(key) {
  const dict = resolveI18nDict(state.lang);
  return dict[key] || I18N.en?.[key] || I18N.ja[key] || key;
}

function applyI18n() {
  // 言語選択前はHTMLの3言語併記テキストのまま（上書きしない）
  if (!state.lang) return;
  document.documentElement.lang = state.lang;
  for (const node of document.querySelectorAll("[data-i18n]")) {
    node.textContent = t(node.dataset.i18n);
  }
  setBanner(state.bannerKey);
  updateLatestButton();
  updateLoadOlderButtonLabel();
  updateTailProgressText();
}

const BANNER_KEYS = new Set(["idle", "live", "paused", "ended", "disconnected"]);

function setBanner(key) {
  state.bannerKey = key;
  el.banner.className = `band banner ${BANNER_KEYS.has(key) ? key : "idle"}`;
  el.banner.textContent = t(`banner_${key}`);
  if (el.reconnectBtn) {
    el.reconnectBtn.hidden = key !== "disconnected";
  }
}

function applyInferenceState(inferenceState) {
  if (el.inferenceBanner) el.inferenceBanner.hidden = inferenceState !== "repreparing";
}

function clearCards() {
  safeCancelRaf(state.renderRafId);
  state.renderRafId = null;
  safeCancelRaf(state.followRafId);
  state.followRafId = null;
  state.renderedCards.clear();
  state.latestCard = null;
  state.visibleStart = 0;
  state.unreadCount = 0;
  if (loadOlderBtn && loadOlderBtn.parentNode) loadOlderBtn.remove();
  if (tailProgressEl && tailProgressEl.parentNode) tailProgressEl.remove();
  el.cards.replaceChildren();
  setFollowing(true);
}

function maybeResetLesson(lessonId) {
  if (!lessonId) return;
  if (state.lessonId && state.lessonId !== lessonId) {
    state.captionRecovery.reset();
    setTailProgress("idle");
    clearCards();
  }
  state.lessonId = lessonId;
}

// ---- 字幕末尾の進行表示（話しています… → 翻訳中…） ----

function ensureTailProgressEl() {
  if (!tailProgressEl) {
    tailProgressEl = document.createElement("div");
    tailProgressEl.id = "tail-progress";
    tailProgressEl.className = "tail-progress";
    tailProgressEl.setAttribute("role", "status");
    tailProgressEl.setAttribute("aria-live", "polite");
  }
  return tailProgressEl;
}

function updateTailProgressText() {
  if (!tailProgressEl || state.tailStage === "idle") return;
  tailProgressEl.textContent = t(`progress_${state.tailStage}`);
}

function syncTailProgressDom() {
  if (state.tailStage === "idle") {
    if (tailProgressEl && tailProgressEl.parentNode) tailProgressEl.remove();
    return;
  }
  const node = ensureTailProgressEl();
  node.dataset.stage = state.tailStage;
  updateTailProgressText();
  const last = el.cards.children.item(el.cards.children.length - 1);
  if (last !== node) {
    el.cards.append(node);
  }
  if (state.following) scrollToLatest();
}

function setTailProgress(stage) {
  safeClearTimeout(state.translatingTimerId);
  state.translatingTimerId = null;
  state.tailStage = stage;
  if (stage === "translating") {
    state.translatingTimerId = setTimeout(() => {
      state.translatingTimerId = null;
      if (state.tailStage === "translating") setTailProgress("idle");
    }, TRANSLATING_TIMEOUT_MS);
  }
  syncTailProgressDom();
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
    const selected = btn.dataset.size === size;
    btn.classList.toggle("selected", selected);
    btn.setAttribute?.("aria-pressed", String(selected));
  }
  storageSet(STORAGE_FONT_SIZE, size);
  if (state.following && !el.captionScreen.hidden) scrollToLatest();
}

function applyTheme(theme) {
  const normalized = VALID_THEMES.has(theme) ? theme : "system";
  if (normalized === "system") {
    document.documentElement.removeAttribute?.("data-theme");
    if (document.documentElement.dataset) delete document.documentElement.dataset.theme;
  } else {
    document.documentElement.setAttribute?.("data-theme", normalized);
    if (document.documentElement.dataset) document.documentElement.dataset.theme = normalized;
  }
  if (el.themeButtons && el.themeButtons.children) {
    for (const btn of el.themeButtons.children) {
      const selected = btn.dataset.themeValue === normalized;
      btn.classList.toggle("selected", selected);
      btn.setAttribute?.("aria-pressed", String(selected));
    }
  }
  storageSet(STORAGE_THEME, normalized);
}

function applyShowJa(on) {
  el.captionScreen.classList.toggle("hide-ja", !on);
  el.jaToggle.checked = on;
  storageSet(STORAGE_SHOW_JA, on ? "1" : "0");
  if (state.following && !el.captionScreen.hidden) scrollToLatest();
}

// ---- 表示設定シート ----

function getSettingsFocusable() {
  if (!el.settingsSheet || typeof el.settingsSheet.querySelectorAll !== "function") return [];
  return [...el.settingsSheet.querySelectorAll(FOCUSABLE_SELECTOR)].filter(
    (node) => !node.disabled && !node.hidden,
  );
}

function setSettingsOpen(open) {
  const isOpen = Boolean(open);
  el.settingsSheet.hidden = !isOpen;
  el.settingsBackdrop.hidden = !isOpen;
  el.settingsBtn.setAttribute?.("aria-expanded", String(isOpen));
  if (isOpen) {
    const focusables = getSettingsFocusable();
    (focusables[0] || el.settingsClose || el.settingsSheet).focus?.();
  } else {
    el.settingsBtn.focus?.();
  }
}

// ---- 自動スクロール追従 & 未読件数 ----

function updateLatestButton() {
  const base = t("latest");
  el.latestBtn.textContent = state.unreadCount > 0 ? `${base} (${state.unreadCount})` : base;
  el.latestBtn.hidden = state.following;
}

function setFollowing(on) {
  const wasFollowing = state.following;
  state.following = on;
  if (on) {
    state.unreadCount = 0;
    const total = state.captionRecovery.captions.length;
    if (total - state.visibleStart > DOM_CAP) {
      state.visibleStart = total - DOM_CAP;
      flushCaptionRender();
    } else if (!wasFollowing) {
      scrollToLatest();
    }
  }
  updateLatestButton();
}

function scrollToLatest() {
  el.cards.scrollTop = el.cards.scrollHeight;
}

function followAfterAppend() {
  if (state.followRafId !== null) return;
  const anchor = state.latestCard;
  state.followRafId = requestAnimationFrame(() => {
    state.followRafId = null;
    if (!state.following) return;
    // 先頭の削除でも scrollTop は減るので、直前の末尾と表示枠の位置で判定する。
    if (anchor?.parentNode === el.cards &&
        anchor.getBoundingClientRect().bottom > el.cards.getBoundingClientRect().bottom + FOLLOW_THRESHOLD_PX) {
      setFollowing(false);
      return;
    }
    scrollToLatest();
  });
}

// ---- 古い履歴を読み込むボタン ----

function ensureLoadOlderBtn() {
  if (!loadOlderBtn) {
    loadOlderBtn = document.createElement("button");
    loadOlderBtn.id = "load-older-btn";
    loadOlderBtn.type = "button";
    loadOlderBtn.addEventListener("click", loadOlderCaptions);
  }
  return loadOlderBtn;
}

function updateLoadOlderButtonLabel() {
  if (!loadOlderBtn || state.visibleStart <= 0) return;
  loadOlderBtn.textContent = `${t("load_older")} (${state.visibleStart})`;
}

function loadOlderCaptions() {
  if (state.visibleStart <= 0) return;
  if (state.following) {
    state.following = false;
    updateLatestButton();
  }
  moveCaptionWindow(Math.max(0, state.visibleStart - LOAD_OLDER_STEP));
}

function moveCaptionWindow(start) {
  // 前後の窓に共通のカードの位置を保つ。高さの違うカードを同数入れ替える場合もある。
  const overlap = state.captionRecovery.captions[Math.max(start, state.visibleStart)];
  const anchor = state.renderedCards.get(overlap.seq);
  const top = anchor?.getBoundingClientRect().top;
  state.visibleStart = start;
  flushCaptionRender();
  if (anchor && anchor.parentNode === el.cards) {
    el.cards.scrollTop += anchor.getBoundingClientRect().top - top;
  }
}

// 全角数字を半角化し、数字以外を取り除いて先頭4桁に揃える
function normalizeJoinCode(raw) {
  return String(raw || "")
    .replace(/[０-９]/g, (ch) => String.fromCharCode(ch.charCodeAt(0) - 0xfee0))
    .replace(/\D/g, "")
    .slice(0, 4);
}

function syncNormalizedCodeInput(rawValue) {
  const normalized = normalizeJoinCode(rawValue);
  if (el.codeInput.value !== normalized) {
    el.codeInput.value = normalized;
  }
  drawCodeCells();
  updateJoinButton();
}

// 透明な入力欄の値を升目へ描き直す。次に入る升目には下線が出る
function drawCodeCells() {
  const value = normalizeJoinCode(el.codeInput.value);
  el.codeCells.forEach((cell, i) => {
    cell.textContent = value[i] || "";
    cell.classList.toggle("next", i === value.length);
  });
}

function updateJoinButton() {
  const connecting = state.ws !== null;
  el.codeInput.disabled = connecting;
  el.langOptions.inert = connecting;
  el.joinBtn.disabled = connecting || !(normalizeJoinCode(el.codeInput.value).length === 4 && state.lang);
}

function selectJoinLanguage(langCode, { persist = true } = {}) {
  state.lang = langCode;
  if (persist) storageSet(STORAGE_LANG, langCode);
  for (const b of el.langOptions.children) {
    b.classList.toggle("selected", b.dataset.code === langCode);
  }
  el.langSelect.value = langCode;
  updateJoinButton();
  applyI18n(); // 参加画面の案内文・ボタンも選択言語に追従（F-07）
}

function submitJoin() {
  syncNormalizedCodeInput(el.codeInput.value);
  if (el.joinBtn.disabled || state.ws !== null) return;
  state.code = el.codeInput.value;
  el.joinError.hidden = true;
  connect(null);
}

// ---- 再接続制御 ----

function cancelReconnectTimer() {
  safeClearTimeout(state.retryTimerId);
  state.retryTimerId = null;
}

function getReconnectLastSeq() {
  // 切断中に言語を切り替えた場合は保持履歴を新言語で取り直す
  return state.langChangedWhileDisconnected ? 0 : state.captionRecovery.resumeAfter(state.lang);
}

function reconnectNow() {
  if (!state.joined || state.ended || state.ws !== null) return;
  cancelReconnectTimer();
  state.retryDelayMs = RETRY_BASE_MS;
  connect(getReconnectLastSeq());
}

async function init() {
  const params = new URLSearchParams(location.search);
  if (params.has("code")) {
    el.codeInput.value = normalizeJoinCode(params.get("code"));
    params.delete("code");
    if (typeof history !== "undefined" && typeof history.replaceState === "function") {
      const nextSearch = params.toString();
      const pathname = location.pathname || "/";
      const hash = location.hash || "";
      history.replaceState(null, "", `${pathname}${nextSearch ? `?${nextSearch}` : ""}${hash}`);
    }
  }
  drawCodeCells();

  try {
    const res = await fetch("/api/config");
    if (!res.ok) throw new Error(`config HTTP ${res.status}`);
    const cfg = await res.json();
    state.languages = cfg.languages;
    for (const lang of cfg.languages) {
      const btn = document.createElement("button");
      btn.type = "button";
      const mark = document.createElement("b");
      mark.textContent = LANG_MARKS[lang.code] || lang.code.toUpperCase();
      const name = document.createElement("span");
      name.textContent = lang.label;
      btn.append(mark, name);
      btn.dataset.code = lang.code;
      btn.addEventListener("click", () => selectJoinLanguage(lang.code));
      el.langOptions.appendChild(btn);

      const opt = document.createElement("option");
      opt.value = lang.code;
      opt.textContent = lang.label;
      el.langSelect.appendChild(opt);
    }
    const savedLang = storageGet(STORAGE_LANG);
    if (savedLang && cfg.languages.some((lang) => lang.code === savedLang)) {
      selectJoinLanguage(savedLang, { persist: false });
    }
  } catch {
    el.joinError.textContent = t("err_connection_failed");
    el.joinError.hidden = false;
  }

  el.codeInput.addEventListener("input", () => syncNormalizedCodeInput(el.codeInput.value));
  el.codeInput.addEventListener("paste", (ev) => {
    const pasted = ev.clipboardData?.getData?.("text");
    if (typeof pasted === "string") {
      ev.preventDefault?.();
      syncNormalizedCodeInput(pasted);
    }
  });
  el.joinForm?.addEventListener("submit", (ev) => {
    ev.preventDefault?.();
    submitJoin();
  });
  el.joinBtn.addEventListener("click", () => submitJoin());
  el.langSelect.addEventListener("change", () => {
    state.prevLang = state.lang;
    state.lang = el.langSelect.value;
    storageSet(STORAGE_LANG, state.lang);
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.langChangedWhileDisconnected = false;
      state.ws.send(JSON.stringify({ type: "set_lang", lang: state.lang }));
    } else if (state.joined) {
      state.langChangedWhileDisconnected = true;
    }
    applyI18n();
    scheduleCaptionRender();
  });
  if (el.reconnectBtn) {
    el.reconnectBtn.addEventListener("click", reconnectNow);
  }

  applyFontSize(storageGet(STORAGE_FONT_SIZE) || "m");
  applyTheme(storageGet(STORAGE_THEME) || "system");
  applyShowJa(storageGet(STORAGE_SHOW_JA) !== "0");
  el.jaToggle.addEventListener("change", () => applyShowJa(el.jaToggle.checked));
  for (const btn of el.sizeButtons.children) {
    btn.addEventListener("click", () => applyFontSize(btn.dataset.size));
  }
  if (el.themeButtons && el.themeButtons.children) {
    for (const btn of el.themeButtons.children) {
      btn.addEventListener("click", () => applyTheme(btn.dataset.themeValue));
    }
  }

  el.settingsBtn.addEventListener("click", () => setSettingsOpen(true));
  el.settingsClose.addEventListener("click", () => setSettingsOpen(false));
  el.settingsBackdrop.addEventListener("click", () => setSettingsOpen(false));
  document.addEventListener("keydown", (ev) => {
    if (el.settingsSheet.hidden) return;
    if (ev.key === "Escape") {
      ev.preventDefault?.();
      setSettingsOpen(false);
      return;
    }
    if (ev.key === "Tab") {
      const focusables = getSettingsFocusable();
      if (focusables.length === 0) {
        ev.preventDefault?.();
        el.settingsSheet.focus?.();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      const inside = typeof el.settingsSheet.contains === "function"
        ? el.settingsSheet.contains(active)
        : focusables.includes(active);
      if (ev.shiftKey) {
        if (active === first || active === el.settingsSheet || !inside) {
          ev.preventDefault?.();
          last.focus?.();
        }
      } else if (active === last || !inside) {
        ev.preventDefault?.();
        first.focus?.();
      }
    }
  });

  const checkScrollFollow = () => {
    state.scrollRafId = null;
    if (state.followRafId !== null) return;
    const atBottom =
      el.cards.scrollHeight - el.cards.scrollTop - el.cards.clientHeight < FOLLOW_THRESHOLD_PX;
    const lastStart = state.captionRecovery.captions.length - DOM_CAP;
    if (atBottom && !state.following && state.visibleStart < lastStart) {
      moveCaptionWindow(Math.min(lastStart, state.visibleStart + LOAD_OLDER_STEP));
      return;
    }
    setFollowing(atBottom);
  };
  el.cards.addEventListener(
    "scroll",
    () => {
      if (typeof requestAnimationFrame === "function") {
        if (state.scrollRafId === null) {
          state.scrollRafId = requestAnimationFrame(checkScrollFollow);
        }
      } else {
        checkScrollFollow();
      }
    },
    { passive: true },
  );
  el.latestBtn.addEventListener("click", () => {
    setFollowing(true);
    scrollToLatest();
  });

  window.addEventListener("online", reconnectNow);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) reconnectNow();
  });

  applyI18n();
}

function connect(lastSeq) {
  if (state.ws) return;
  cancelReconnectTimer();
  state.joinRejected = false;
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  state.ws = ws;
  updateJoinButton();

  ws.addEventListener("open", () => {
    if (state.ws !== ws) return;
    const msg = { type: "join", role: "student", code: state.code, lang: state.lang };
    if (lastSeq !== null && lastSeq !== undefined) {
      msg.last_seq = state.langChangedWhileDisconnected ? 0 : lastSeq;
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
    setTailProgress("idle");
    applyInferenceState("ready");
    if (!state.joined) {
      if (!state.joinRejected) {
        el.joinError.textContent = t("err_connection_failed");
        el.joinError.hidden = false;
      }
      return;
    }
    if (state.ended) return;
    setBanner("disconnected");
    // 指数バックオフ＋ジッタで自動再接続し、last_seq で欠落分を差分復元する（E-06）。
    // ジッタはAP瞬断復帰時に全端末が同時再接続するのを避けるため
    const jitter = 0.7 + Math.random() * 0.6;
    state.retryTimerId = setTimeout(() => {
      state.retryTimerId = null;
      connect(getReconnectLastSeq());
    }, state.retryDelayMs * jitter);
    state.retryDelayMs = Math.min(state.retryDelayMs * 2, RETRY_MAX_MS);
  });
}

function handleMessage(msg) {
  switch (msg.type) {
    case "joined":
      state.joined = true;
      state.joinRejected = false;
      state.langChangedWhileDisconnected = false;
      state.sessionState = msg.session_state;
      state.ended = msg.session_state === "ended";
      state.retryDelayMs = RETRY_BASE_MS; // 再接続成功でバックオフをリセット
      cancelReconnectTimer();
      maybeResetLesson(msg.lesson_id);
      state.captionRecovery.applyHistoryFloor(msg.history_from);
      el.joinScreen.hidden = true;
      el.captionScreen.hidden = false;
      el.langSelect.value = state.lang;
      applyI18n();
      setBanner(msg.session_state);
      el.recordIndicator.hidden = !msg.recording;
      el.speakingIndicator.hidden = !msg.speaking; // 発話の途中で参加した場合（#29）
      setTailProgress(msg.session_state === "live" && msg.speaking ? "speaking" : "idle");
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
      if (msg.on) {
        if (state.sessionState === "live") setTailProgress("speaking");
      } else if (state.sessionState === "live" && state.tailStage === "speaking") {
        setTailProgress("translating");
      } else {
        setTailProgress("idle");
      }
      break;
    case "join_rejected": {
      state.joinRejected = true;
      if (state.joined && msg.reason === "rate_limited") {
        // 再接続中の一時ブロック: 接続を切ってバックオフ再試行に任せる
        state.ws.close();
        break;
      }
      if (msg.reason === "bad_code") {
        state.lessonId = "";
        state.captionRecovery = new CaptionRecovery();
        setTailProgress("idle");
        clearCards();
      }
      if (state.joined) {
        // 再接続中にコードが無効化された（サーバー再起動等）: 参加画面へ戻す
        state.joined = false;
        cancelReconnectTimer();
        el.settingsSheet.hidden = true;
        el.settingsBackdrop.hidden = true;
        el.settingsBtn.setAttribute?.("aria-expanded", "false");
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
      const captions = state.captionRecovery.captions;
      const prevMaxSeq = captions.length > 0 ? captions[captions.length - 1].seq : 0;
      const change = state.captionRecovery.accept(msg, state.lang);
      if (!change) break;
      const isNewLatest = change.kind === "insert" && msg.seq > prevMaxSeq;
      if (isNewLatest) {
        if (state.tailStage === "translating") setTailProgress("idle");
        if (!state.following) {
          state.unreadCount += 1;
          updateLatestButton();
          if (change.index >= state.visibleStart + DOM_CAP) {
            state.latestCard?.classList.remove("latest");
            state.latestCard = null;
            break;
          }
        }
      }
      if (change.kind === "insert") {
        if (state.following) {
          state.visibleStart = Math.max(0, state.captionRecovery.captions.length - DOM_CAP);
        } else if (
          change.index < state.visibleStart &&
          state.captionRecovery.captions.length > DOM_CAP
        ) {
          // 既に表示中の位置を保つため先頭側の挿入ぶんだけ窓起点を進める
          state.visibleStart += 1;
        } else if (!isNewLatest && change.index >= state.visibleStart) {
          state.preserveScrollOnNextRender = true;
        }
      }
      // 終了通知より遅れた訳は、次の描画フレームまでに時限が替わっても反映する。
      if (state.ended) flushCaptionRender({ appendLatest: isNewLatest });
      else scheduleCaptionRender();
      break;
    }
    case "session":
      maybeResetLesson(msg.lesson_id);
      state.sessionState = msg.state;
      state.ended = msg.state === "ended";
      if (msg.state !== "live") {
        el.speakingIndicator.hidden = true; // 非liveで残さない（#29）
        setTailProgress("idle");
      }
      if (state.ended) {
        cancelReconnectTimer();
        flushCaptionRender();
      }
      setBanner(msg.state);
      break;
    case "error":
      // set_lang が拒否された場合は選択を元に戻す
      if (msg.code === "bad_lang" && state.prevLang) {
        state.lang = state.prevLang;
        el.langSelect.value = state.prevLang;
        storageSet(STORAGE_LANG, state.prevLang);
        applyI18n();
        scheduleCaptionRender();
      }
      break;
  }
}

// ---- 字幕カード生成・フレーム単位バッチ描画 ----

function formatCaptionTime(createdAt) {
  let date = null;
  if (typeof createdAt === "string" && createdAt) {
    const parsed = new Date(createdAt);
    if (!Number.isNaN(parsed.getTime())) date = parsed;
  }
  if (!date) date = new Date();
  return date.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function makeUntranslatedTag() {
  const tag = document.createElement("span");
  tag.className = "untranslated-tag";
  tag.dataset.i18n = "untranslated_badge";
  tag.textContent = t("untranslated_badge");
  return tag;
}

function makeDelayTag() {
  const tag = document.createElement("span");
  tag.className = "delay-tag";
  tag.dataset.i18n = "delayed"; // 言語変更時に applyI18n で追従させる
  tag.textContent = t("delayed");
  return tag;
}

function createCaptionCard(msg) {
  const untranslated = Boolean(msg.untranslated);
  const card = document.createElement("div");
  card.className = untranslated ? "card untranslated" : "card";
  card.dataset.seq = String(msg.seq);
  card.dataset.lang = msg.lang || "";
  card.dataset.text = msg.text || "";
  card.dataset.untranslated = String(untranslated);
  if (msg.created_at) card.dataset.createdAt = msg.created_at;

  const text = document.createElement("p");
  text.className = "text";
  text.lang = untranslated ? "ja" : msg.lang;
  text.textContent = msg.text;
  card.append(text);

  if (untranslated) card.append(makeUntranslatedTag());
  if (msg.delay_ms >= DELAY_NOTICE_MS) card.append(makeDelayTag());

  const ja = document.createElement("p");
  ja.className = "ja";
  ja.lang = "ja";
  ja.textContent = msg.ja;
  card.append(ja);

  const time = document.createElement("span");
  time.className = "time";
  time.textContent = formatCaptionTime(msg.created_at);
  card.append(time);
  return card;
}

function updateCaptionCard(card, msg) {
  const untranslated = Boolean(msg.untranslated);
  const lang = msg.lang || "";
  const textValue = msg.text || "";
  const untranslatedStr = String(untranslated);
  const createdChanged = Boolean(msg.created_at && card.dataset.createdAt !== msg.created_at);
  if (
    card.dataset.lang === lang &&
    card.dataset.text === textValue &&
    card.dataset.untranslated === untranslatedStr &&
    !createdChanged
  ) {
    return;
  }
  card.dataset.lang = lang;
  card.dataset.text = textValue;
  card.dataset.untranslated = untranslatedStr;
  const text = card.querySelector(".text");
  text.lang = untranslated ? "ja" : lang;
  text.textContent = textValue;
  card.classList.toggle("untranslated", untranslated);

  const existingTag = card.querySelector(".untranslated-tag");
  if (untranslated && !existingTag) {
    text.after(makeUntranslatedTag());
  } else if (!untranslated && existingTag) {
    existingTag.remove();
  }

  if (createdChanged) {
    card.dataset.createdAt = msg.created_at;
    const time = card.querySelector(".time");
    if (time) time.textContent = formatCaptionTime(msg.created_at);
  }
}

function insertNodesBefore(nodes, ref) {
  if (nodes.length === 0) return;
  if (nodes.length > 1 && typeof document.createDocumentFragment === "function") {
    const fragment = document.createDocumentFragment();
    for (const node of nodes) fragment.appendChild(node);
    el.cards.insertBefore(fragment, ref);
    return;
  }
  for (const node of nodes) {
    el.cards.insertBefore(node, ref);
  }
}

function scheduleCaptionRender() {
  if (typeof requestAnimationFrame === "function") {
    if (state.renderRafId === null) {
      state.renderRafId = requestAnimationFrame(() => {
        state.renderRafId = null;
        flushCaptionRender();
      });
    }
    return;
  }
  flushCaptionRender();
}

function removeCaptionCard(seq) {
  const card = state.renderedCards.get(seq);
  if (!card) return;
  card.remove();
  state.renderedCards.delete(seq);
  if (state.latestCard === card) state.latestCard = null;
}

function flushCaptionRender(options = {}) {
  // 追従中の末尾追加だけなら窓は最大1件ずれる。言語変更などの描画待ちは全件反映する。
  const appendOnly = options.appendLatest && state.following && state.renderRafId === null;
  // カード自体はすぐ挿入し、高さを使う追従スクロールだけを同一フレームでまとめる。
  if (appendOnly && typeof requestAnimationFrame === "function") followAfterAppend();
  safeCancelRaf(state.renderRafId);
  state.renderRafId = null;

  const captions = state.captionRecovery.captions;
  const total = captions.length;
  if (state.following) {
    state.visibleStart = Math.max(0, total - DOM_CAP);
  } else {
    state.visibleStart = Math.max(0, Math.min(state.visibleStart, total));
  }

  const preserveScrollHeight =
    Boolean(options.preserveScrollHeight) || state.preserveScrollOnNextRender;
  state.preserveScrollOnNextRender = false;
  const prevScrollHeight = preserveScrollHeight ? el.cards.scrollHeight : 0;
  const prevScrollTop = preserveScrollHeight ? el.cards.scrollTop : 0;

  const visible = appendOnly ? captions.slice(-1) : captions.slice(state.visibleStart, state.visibleStart + DOM_CAP);

  // 表示窓外の古いカードをDOMから除去（メモリ上の配列は保持）
  if (appendOnly) {
    if (state.visibleStart > 0) removeCaptionCard(captions[state.visibleStart - 1].seq);
  } else {
    const visibleSeqs = new Set(visible.map((c) => c.seq));
    for (const seq of state.renderedCards.keys()) {
      if (!visibleSeqs.has(seq)) removeCaptionCard(seq);
    }
  }

  // 先頭の「古い履歴を読み込む」ボタン
  if (state.visibleStart > 0) {
    const btn = ensureLoadOlderBtn();
    updateLoadOlderButtonLabel();
    if (el.cards.children.item(0) !== btn) {
      el.cards.insertBefore(btn, el.cards.children.item(0));
    }
  } else if (loadOlderBtn && loadOlderBtn.parentNode) {
    loadOlderBtn.remove();
  }

  // 窓内の字幕カードを連続バッチごとに DocumentFragment で挿入・更新する
  const tailRef = tailProgressEl && tailProgressEl.parentNode === el.cards ? tailProgressEl : null;
  let pendingBatch = [];
  for (const caption of visible) {
    const msg = state.captionRecovery.forLanguage(caption, state.lang)
      ?? { ...caption, lang: state.lang, text: caption.ja, untranslated: true };
    const existing = state.renderedCards.get(msg.seq);
    if (existing) {
      if (pendingBatch.length > 0) {
        insertNodesBefore(pendingBatch, existing);
        pendingBatch = [];
      }
      updateCaptionCard(existing, msg);
    } else {
      const card = createCaptionCard(msg);
      state.renderedCards.set(msg.seq, card);
      pendingBatch.push(card);
    }
  }
  if (pendingBatch.length > 0) {
    insertNodesBefore(pendingBatch, tailRef);
  }

  // 最新カードの強調を .latest クラスで管理（文字サイズ・高さは変えない）
  const newestCard =
    visible.length > 0 && visible[visible.length - 1] === captions[total - 1]
      ? state.renderedCards.get(visible[visible.length - 1].seq) || null : null;
  if (state.latestCard && state.latestCard !== newestCard) {
    state.latestCard.classList.remove("latest");
  }
  if (newestCard) {
    newestCard.classList.add("latest");
  }
  state.latestCard = newestCard;

  syncTailProgressDom();

  if (state.following) {
    if (state.followRafId === null) scrollToLatest();
  } else if (preserveScrollHeight) {
    el.cards.scrollTop = prevScrollTop + (el.cards.scrollHeight - prevScrollHeight);
  }
}

init();
