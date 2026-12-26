"use strict";

const fs = require("node:fs");
const { CaptionRecovery } = require(process.argv[2]);

const cases = JSON.parse(fs.readFileSync(0, "utf8"));
const observations = cases.map(({ language, frames, resume }) => {
  const recovery = new CaptionRecovery();
  if (resume) {
    const previous = language === "en" ? "zh" : "en";
    const send = (seq, lang, untranslated = false) =>
      recovery.accept({ seq, lang, text: lang + seq, untranslated }, lang);
    for (const seq of resume.order) {
      const state = resume.cards[seq - 1];
      if (state !== "missing") send(seq, previous);
      if (state === "translated" || state === "fallback") send(seq, language, state === "fallback");
    }
    recovery.applyHistoryFloor(resume.floor);
    const after = recovery.resumeAfter(language);
    for (let seq = after + 1; seq <= resume.cards.length; seq++) send(seq, language);
    return {
      after,
      translated: recovery.captions
        .filter(card => card.seq >= resume.floor && card.lang === language && !card.untranslated)
        .map(card => card.seq),
    };
  }
  for (const frame of frames) {
    if (frame.type === "joined") recovery.applyHistoryFloor(frame.history_from);
    if (frame.type === "caption") recovery.accept(frame, language);
  }
  return { last_seq: recovery.lastSeq, cards: recovery.captions };
});
process.stdout.write(JSON.stringify(observations));
