"""翻訳前のみに適用する日本語の軽量フィラー除去。

ASR 原文（`Utterance.text_ja`・先生画面・授業記録）は変更せず、
MT へ渡す直前の入力から独立した言い淀みだけを取り除く。
内容語（例: 「あの人」「その通り」「まあまあ」）は決して改変しない。
"""

from __future__ import annotations

import re

# 最長一致順に並べた、独立セグメントとしてのみ除去する安全な言い淀み一覧。
FILLERS: tuple[str, ...] = (
    "えーっと",
    "えーと",
    "えっと",
    "ええと",
    "えー",
    "あのう",
    "あのー",
    "あの",
    "そのー",
    "まあ",
    "うーん",
    "んー",
)

_SEP = r"[、，,。．…・\s]"
_FILLER_ALT = "|".join(re.escape(item) for item in FILLERS if item != "あの")
_LEADING_RE = re.compile(rf"^\s*(?:{_FILLER_ALT}){_SEP}+")
_MEDIAL_RE = re.compile(rf"({_SEP}+)(?:{_FILLER_ALT})({_SEP}+)")
_TRAILING_RE = re.compile(rf"({_SEP}+)(?:{_FILLER_ALT})({_SEP}*)$")
_PUNCT_ONLY_RE = re.compile(r"^[\s、，,。．…・!！?？「」『』（）()]+$")

# 「あの」自体を読む列挙・引用と区別できる場合だけ除く。
# 「質問は…」「地図を…」のように名詞と助詞で始まる一節か、「あの人…」への言い直しに限る。
_NOUN_CHAR = r"[一-龠々ァ-ヶー]"
_LEADING_ANO_RE = re.compile(
    rf"^あの[、，,\s]+(?=(?:{_NOUN_CHAR}+[はがを]|あの{_NOUN_CHAR})[^、，,。．…・\s「『！？!?]+[。．！？!?]?$)"
)


def _keep_separator(before_sep: str, after_sep: str) -> str:
    if "。" in before_sep:
        return before_sep
    if "。" in after_sep:
        return "。"
    return before_sep


def strip_fillers_for_mt(text_ja: str) -> str:
    """翻訳直前のテキストから独立したフィラーだけを除去する。

    除去後に空文字または句読点のみになる場合（例: 「えーと」「えーと、あのー。」）は、
    発話の意味・存在を失わないよう原文をそのまま返す。
    """
    if not text_ja or not text_ja.strip():
        return text_ja

    cleaned = text_ja
    while True:
        updated = _LEADING_RE.sub("", cleaned)
        if updated == cleaned:
            break
        cleaned = updated

    while True:
        match = _TRAILING_RE.search(cleaned)
        if match is None:
            break
        before_sep, after_sep = match.group(1), match.group(2)
        if "。" in before_sep:
            replacement = before_sep
        elif "。" in after_sep:
            replacement = "。"
        else:
            replacement = ""
        updated = cleaned[: match.start()] + replacement
        if updated == cleaned:
            break
        cleaned = updated

    while True:
        updated = _MEDIAL_RE.sub(lambda m: _keep_separator(m.group(1), m.group(2)), cleaned)
        if updated == cleaned:
            break
        cleaned = updated

    cleaned = _LEADING_ANO_RE.sub("", cleaned.strip())
    if not cleaned or _PUNCT_ONLY_RE.match(cleaned) or cleaned in FILLERS:
        return text_ja
    return cleaned
