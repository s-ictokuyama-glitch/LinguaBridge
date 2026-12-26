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

# 中点は語を並べる記号なので、言い淀みの境界にしない。
_SEP = r"[、，,。．…\s]"
_FILLER_ALT = "|".join(re.escape(item) for item in FILLERS if item != "あの")
_CANDIDATE_RE = re.compile(rf"(?:{_FILLER_ALT})(?:{_SEP}+|$)")
_PUNCT_ONLY_RE = re.compile(r"^[\s、，,。．…・!！?？「」『』（）()]+$")

# 短い仮名語や引用の読み上げを保護する。助詞や「です」「ます」で終わる節は含めない。
_KANA_WORD = r"[ぁ-ゖァ-ヶー]{1,4}(?<![はがをにでの])(?<!です)(?<!ます)"
_QUOTED_WORD = r"[^「」『』、，,。．・\s]{1,4}"
_ITEM = rf"(?:{_KANA_WORD}|「{_QUOTED_WORD}」|『{_QUOTED_WORD}』)"
_COMMA = r"\s*[、，,]\s*"
_WORD_LIST_RE = re.compile(rf"{_ITEM}(?:{_COMMA}{_ITEM})+[。．！!]?")

# 3語以上の列挙は最初の語を削る前に判定する。言い淀みが2つ続く導入は除く。
_QUOTE = r"(?:「[^「」]+」|『[^『』]+』)"
_EMBEDDED_LIST = (
    rf"(?:^|[、，,。．])\s*(?!(?:(?:{_FILLER_ALT}){_COMMA}){{2}})"
    rf"{_ITEM}(?:{_COMMA}{_ITEM}){{2,}}(?=[はがをにでのと。．！？!?]|です|$)"
)
_REMAINING_RE = re.compile(rf"({_EMBEDDED_LIST}|{_QUOTE})|(^|{_SEP}+)(?:{_FILLER_ALT})({_SEP}+|$)")

# 「あの」自体を読む列挙・引用と区別できる場合だけ除く。
# 「質問は…」「地図を…」のように名詞と助詞で始まる一節か、「あの人…」への言い直しに限る。
_NOUN_CHAR = r"[一-龠々ァ-ヶー]"
# 片仮名で読むこそあどの物・人・方向・場所の指示語は、助詞の前でも項目として残す。
_DEMONSTRATIVE = r"(?:[コソアド](?:レ(?:ラ)?|イツ(?:ラ)?|チラ|ッチ)|[コソド]コ|アソコ)"
_LEADING_ANO_RE = re.compile(
    rf"^あの[、，,\s]+(?!{_DEMONSTRATIVE}[はがを])"
    rf"(?=(?:{_NOUN_CHAR}+[はがを]|あの{_NOUN_CHAR})[^、，,。．…・\s「『！？!?]+[。．！？!?]?$)"
)


def _keep_separator(match: re.Match[str]) -> str:
    protected, before_sep, after_sep = match.groups()
    if protected:
        return protected
    if not before_sep:
        return ""
    if "。" in before_sep:
        return before_sep
    if "。" in after_sep:
        return "。"
    return "" if match.end() == len(match.string) else before_sep


def strip_fillers_for_mt(text_ja: str) -> str:
    """翻訳直前のテキストから独立したフィラーだけを除去する。

    除去後に空文字または句読点のみになる場合（例: 「えーと」「えーと、あのー。」）は、
    発話の意味・存在を失わないよう原文をそのまま返す。
    """
    cleaned = text_ja.strip()
    match = _CANDIDATE_RE.search(cleaned)
    if match and _WORD_LIST_RE.fullmatch(cleaned):
        return text_ja
    while match:
        updated = _REMAINING_RE.sub(_keep_separator, cleaned)
        if updated == cleaned:
            break
        cleaned = updated.strip()
        match = _CANDIDATE_RE.search(cleaned)

    if cleaned.startswith("あの"):
        cleaned = _LEADING_ANO_RE.sub("", cleaned)
    if cleaned != text_ja and (not cleaned or _PUNCT_ONLY_RE.match(cleaned) or cleaned in FILLERS):
        return text_ja
    return cleaned
