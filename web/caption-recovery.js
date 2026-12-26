"use strict";

class CaptionRecovery {
  #lastSeq = 0;
  #expiredThrough = 0;
  #captions = [];

  get lastSeq() {
    return this.#lastSeq;
  }

  get captions() {
    return this.#captions;
  }

  get count() {
    return this.#captions.length;
  }

  reset() {
    this.#lastSeq = 0;
    this.#expiredThrough = 0;
    this.#captions = [];
  }

  applyHistoryFloor(historyFrom) {
    const expiredThrough = historyFrom - 1;
    if (expiredThrough > this.#expiredThrough) this.#expiredThrough = expiredThrough;
    if (expiredThrough > this.#lastSeq) {
      this.#lastSeq = expiredThrough;
      this.#advance(this.#insertionIndex(historyFrom));
    }
  }

  resumeAfter(selectedLang) {
    // 通し番号が揃っていても、別言語のカードと原文代替は翻訳を取り直す。
    let seq = this.#expiredThrough;
    for (let i = this.#insertionIndex(seq + 1); i < this.#captions.length; i++) {
      const card = this.#captions[i];
      if (card.seq !== seq + 1 || card.lang !== selectedLang || card.untranslated) break;
      seq = card.seq;
    }
    return seq;
  }

  accept(caption, selectedLang) {
    if (caption.lang !== selectedLang) return null;

    const index = this.#insertionIndex(caption.seq);
    const existing = this.#captions[index];
    if (existing?.seq === caption.seq) {
      if (existing.lang === caption.lang && (!existing.untranslated || caption.untranslated)) {
        return null;
      }
      this.#captions[index] = {
        ...existing,
        ja: caption.ja ?? existing.ja,
        lang: caption.lang,
        text: caption.text,
        delay_ms: caption.delay_ms ?? existing.delay_ms,
        untranslated: Boolean(caption.untranslated),
        created_at: caption.created_at ?? existing.created_at,
      };
      return { kind: "replace", index };
    }

    this.#captions.splice(index, 0, caption);
    this.#advance(index);
    return { kind: "insert", index };
  }

  #insertionIndex(seq) {
    let start = 0;
    let end = this.#captions.length;
    while (start < end) {
      const middle = Math.floor((start + end) / 2);
      if (this.#captions[middle].seq < seq) {
        start = middle + 1;
      } else {
        end = middle;
      }
    }
    return start;
  }

  #advance(index) {
    while (this.#captions[index]?.seq === this.#lastSeq + 1) {
      this.#lastSeq += 1;
      index += 1;
    }
  }
}

if (typeof module !== "undefined") {
  module.exports = { CaptionRecovery };
}
