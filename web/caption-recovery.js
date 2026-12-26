"use strict";

class CaptionRecovery {
  #lastSeq = 0;
  #expiredThrough = 0;
  #captions = [];
  #savedTranslations = new Map();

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
    this.#savedTranslations.clear();
  }

  applyHistoryFloor(historyFrom) {
    const expiredThrough = historyFrom - 1;
    if (expiredThrough > this.#expiredThrough) this.#expiredThrough = expiredThrough;
    if (expiredThrough > this.#lastSeq) {
      this.#lastSeq = expiredThrough;
      this.#advance(this.#insertionIndex(historyFrom));
    }
  }

  forLanguage(caption, lang) {
    if (caption.lang === lang) return caption;
    return this.#savedTranslations.get(lang)?.get(caption.seq);
  }

  resumeAfter(selectedLang) {
    let seq = this.#expiredThrough;
    for (let i = this.#insertionIndex(seq + 1); i < this.#captions.length; i++) {
      const card = this.forLanguage(this.#captions[i], selectedLang);
      if (!card || card.seq !== seq + 1 || card.untranslated) break;
      seq = card.seq;
    }
    return seq;
  }

  accept(caption, selectedLang) {
    if (caption.lang !== selectedLang) return null;

    const index = this.#insertionIndex(caption.seq);
    const existing = this.#captions[index];
    if (existing?.seq === caption.seq) {
      const current = this.forLanguage(existing, selectedLang);
      if (current && (!current.untranslated || caption.untranslated)) return null;
      // 再送範囲を過ぎても言語を戻せるよう、置き換える前の訳だけを退避する。
      if (!existing.untranslated) {
        if (!this.#savedTranslations.has(existing.lang)) this.#savedTranslations.set(existing.lang, new Map());
        this.#savedTranslations.get(existing.lang).set(existing.seq, existing);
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
