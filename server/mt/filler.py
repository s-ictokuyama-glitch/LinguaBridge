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
_CANDIDATE_RE = re.compile(rf"(?:{_FILLER_ALT})({_SEP}+|$)")
_PUNCT_ONLY_RE = re.compile(r"^[\s、，,。．…・!！?？「」『』（）()]+$")

# 短い仮名語、英字、引用の読み上げを保護する。助詞や「です」「ます」で終わる節は含めない。
_SHORT_KANA = r"[ぁ-ゖァ-ヶー]{1,4}"
_KANA_WORD = rf"{_SHORT_KANA}(?<![はがをにでの])(?<!です)(?<!ます)"
_QUOTED_WORD = r"[^「」『』、，,。．・\s]{1,4}"
_ITEM = rf"(?:{_KANA_WORD}|[A-Za-zＡ-Ｚａ-ｚ]|[0-9０-９]+|「{_QUOTED_WORD}」|『{_QUOTED_WORD}』)"
_LIST_SEP = r"[、，,・\s]+"
# 区切りまで読めた語を分割し直して「えーと」の末尾を助詞と誤認しない。
_WORDS = rf"(?:{_ITEM}{_LIST_SEP})++{_ITEM}"
_WORD_LIST_RE = re.compile(rf"{_WORDS}[。．！!]?")

# 言い淀みに続く指示や質問は列挙に含めない。語を読む、書く、比べる指示は保護する。
# 発話の引用に選択肢の引用が含まれる場合も、外側の括弧までを一つとする。
_QUOTE = r"(?:「(?:[^「」]++|「[^「」]*」)++」|『(?:[^『』]++|『[^『』]*』)++』)"
_FILLER_ITEM = rf"(?:(?:{_FILLER_ALT}){_LIST_SEP})"
_NUMBER_CHARS = "〇零一二三四五六七八九十百0123456789０１２３４５６７８９"
_NUMBER_CHAR = rf"[{_NUMBER_CHARS}]"
_NUMBER = rf"{_NUMBER_CHAR}+"
_UNIT = r"(?:文字|語|音|つ|個|択)"
_COUNT = rf"{_NUMBER}{_UNIT}"
_ORDINAL = rf"(?:第{_NUMBER}(?:{_UNIT}|番)|{_NUMBER}(?:{_UNIT}|番)[目め])"
_DEICTIC = r"(?:[こそあど](?:れら?|ちら|っち|う)|[こそど]こ|あそこ)"
_COUNT_REFERENCE = rf"(?:[こそあど]|{_DEICTIC})"
_COUNT_INSTRUCTION = rf"(?:次|以下|つぎ|{_COUNT_REFERENCE})の(?:{_ORDINAL}|{_COUNT})"
_FROM_TOPIC = rf"(?:今|いま|これ|ここ|{_COUNT})"
_TOPIC_START = (
    rf"(?:{_SHORT_KANA}[？?]|[こそあど]の[一-龠々ァ-ヶ]"
    rf"|{_COUNT_INSTRUCTION}|{_FROM_TOPIC}から選"
    rf"|{_DEICTIC}[はがをにで]"
    r"|(?:きのう|きょう|あした|あす|いま|つぎ|こんど)は)"
)
_CLAUSE_START = (
    rf"(?:{_TOPIC_START}"
    rf"|{_KANA_WORD}[はがをにで](?![読書比並]|発音)[^、，,。．…・\s]*(?:ます|ください|ですか))"
)
_POSTPOSITION = r"(?:[はがをにでのと]|です)"
_EMBEDDED_LIST = (
    rf"(?:^|[、，,。．\s])\s*(?!{_FILLER_ITEM}++{_CLAUSE_START})"
    rf"(?:{_WORDS}(?={_POSTPOSITION}|[。．！？!?]|$)"
    rf"|(?!{_FILLER_ITEM}++[はがにで])(?:{_ITEM}{_LIST_SEP}){{2,}}+(?={_POSTPOSITION}))"
)
# 個数や選択・読み上げの指示を伴う列挙には数字、漢字や長い語も入る。
# 後ろに続く一文まで保護せず、語を区切った所からの読み直しも避ける。
# 「思い出す」の送り仮名は含め、「北極と南極」「次の文」の助詞は越えない。
_INFLECTION = r"(?:(?![はがをにでのと])[ぁ-ゖァ-ヶー])"
_MIXED_WORD = rf"{_INFLECTION}*+[一-龠々]++(?:{_INFLECTION}|[一-龠々])*"
_READ_ITEM = (
    rf"(?:[ぁ-ゖァ-ヶー]+|{_MIXED_WORD}|[A-Za-zＡ-Ｚａ-ｚ0-9０-９]+"
    r"|「[^「」、，,。．・\s]+」|『[^『』、，,。．・\s]+』)"
)
_READING_END = r"から選|のうち|に丸|を(?:読|書|比|並|選ん|発音)"
_READING_ITEMS = rf"(?:{_READ_ITEM}{_LIST_SEP})*+"
_LAST_READING = rf"{_READ_ITEM}(?={_READING_END})"
# 漢字で始まる節なら、漢字の直後か列挙の末尾に読み上げの指示がある場合だけ保護する。
_KANJI_CLAUSE_RE = re.compile(
    rf"[一-龠々]++(?!{_INFLECTION}|{_READING_END}|{_LIST_SEP}"
    rf"{_READING_ITEMS}(?:{_LAST_READING}|{_POSTPOSITION}))"
)
_READING = rf"{_LIST_SEP}(?!{_FILLER_ITEM}*+{_TOPIC_START}){_READING_ITEMS}{_LAST_READING}"
# 助詞の後の唯一の語や独立した一文を消すと、解答が空になる。次の文の区切りは残す。
_REPLY_SEP = r"[、，,…\s]++"
_REPLY_END = r"\s*(?:[。．]|$)"
_REPLY_NOUN = r"(?:答え|正解|解答|回答)"
# 漢字を含む列は、解答の見出しと列全体にかかる助詞がそろう場合に保護する。
_ANSWER_LIST = rf"{_REPLY_NOUN}[はがも]?{_LIST_SEP}(?:{_READ_ITEM}{_LIST_SEP}){{2,}}+(?={_POSTPOSITION})"
_NUMBER_LABEL_CHARS = _NUMBER_CHARS + "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"
_LETTER_LABEL_PREFIXES = ("空欄", "設問")
_INDEXED_LABEL = rf"(?:[{_NUMBER_LABEL_CHARS}][)）]?|(?:{'|'.join(_LETTER_LABEL_PREFIXES)})[ァ-ヶA-Za-zＡ-Ｚａ-ｚ])"
_REPLY_CUES = "はがもえ解答す、，,…)）" + _NUMBER_LABEL_CHARS
_REPLY_LABEL = rf"(?:[はがも]|{_REPLY_NOUN}|{_INDEXED_LABEL})"
# 「前者は、…、後者は、…」のように次の題が続くときも、直前の答えはそこで完結する。
_TOPIC_CHAR = r"[^、，,…\s。．！？!?]"
_NEXT_TOPIC_RE = re.compile(
    rf"(?!では){_TOPIC_CHAR}*(?:{_REPLY_LABEL}{_REPLY_SEP}|{_TOPIC_CHAR}は"
    rf"|(?:{_REPLY_NOUN}|{_NUMBER_CHAR}|[①-⑳])[がも]){_TOPIC_CHAR}"
)
_REPLY = (
    rf"{_REPLY_LABEL}{_REPLY_SEP}(?:{_FILLER_ALT})(?={_REPLY_END}|{_REPLY_SEP}{_NEXT_TOPIC_RE.pattern})"
    rf"|[。．]\s*(?:{_FILLER_ALT})(?={_REPLY_END})"
)
# 読点を挟んでも、格助詞や文末の判定詞の直前にある語は文の構成要素になる。
_DEPENDENT = (
    rf"{_REPLY_SEP}(?:を|[がにでとはのも](?=[一-龠々])"
    r"|(?:です|でした|でしょう|である|だ|だった|だろう)(?:か|よ|よね|ね)?(?=[、，,。．！？!?\s]|$))"
)
# 個数の指示が別の発話に分かれても、二つの名詞述語に挟まれた返事を残す。
_NOMINAL_REPLY = r"[一-龠々ァ-ヶーＡ-Ｚａ-ｚA-Za-z]++です"
_PARALLEL_REPLIES = (
    rf"(?:^|(?<=[。．]))\s*{_NOMINAL_REPLY}{_REPLY_SEP}(?:{_FILLER_ALT})"
    rf"{_REPLY_SEP}{_NOMINAL_REPLY}(?={_REPLY_END})"
)
_REMAINING_RE = re.compile(
    rf"(?:{_EMBEDDED_LIST}|{_QUOTE}|{_ANSWER_LIST}|{_REPLY}|{_PARALLEL_REPLIES})"
    rf"|(^|{_SEP}+)(?:{_FILLER_ALT})(?:{_READING}|(?={_DEPENDENT})|({_SEP}+|$))"
)

# 個数を明示した読み上げでは、項目が一文でも引用内に読点があっても一つと数える。
_LIST_END_RE = re.compile(
    rf"の(?P<ordinal>{_ORDINAL})|[の、，,・\s](?P<size>{_NUMBER}){_UNIT}"
    r"|(?P<source>(?:の中)?から)"
)
_FROM_TOPIC_RE = re.compile(_FROM_TOPIC)
_QUOTE_OR_LIST_END_RE = re.compile(rf"{_QUOTE}|{_LIST_END_RE.pattern}")
_LIST_ITEM_RE = re.compile(rf"[。．]|(?:{_QUOTE}|[^、，,。．・\s「『])+")
_CONNECTORS = frozenset(("または", "あるいは", "もしくは", "それとも", "および", "そして"))
# 個数が操作の対象なら列の一部かもしれない。集合の指定、総数の断定、
# または「二つを読みます」のように項目を一括して読み上げる完結文に限る。
_TOTAL_END_RE = re.compile(r"(?:(?<=択)から|のうち|の中から|(?:です|(?<=[つ個])を読みます)(?:[。．！!]|$))")
_NUMBER_RE = re.compile(_NUMBER)
_TRAILING_FILLERS_RE = re.compile(rf"(?:^|(?<={_SEP})){_FILLER_ITEM}++$")
_INSTRUCTION_RE = re.compile(_COUNT_INSTRUCTION)
_REFERENCE_RE = re.compile(_COUNT_REFERENCE)
_DEICTIC_WORD_RE = re.compile(_DEICTIC)

# 前置された個数は、後続の一文に実際に並ぶ項目と照合する。
_LIST_LABELS = ("選択肢", "候補", "返事", "例", "感動詞")
_LIST_LABEL = "(?:" + "|".join(_LIST_LABELS) + ")"
_LIST_COUNTER = rf"(?:{_UNIT}|種類)"
# 見出しには必ず項目名か、数字の末尾と助数詞がある。引用の探索はその場合だけ行う。
_HEADING_INITIAL_RE = re.compile(
    rf"[第問{''.join(label[0] for label in _LIST_LABELS)}]|{_NUMBER_CHAR}"
)
_LIST_HEADING_CUE_RE = re.compile(
    rf"{_LIST_LABEL}|{_NUMBER_CHAR}(?:{_LIST_COUNTER}|番|問)|(?:第|問題?){_NUMBER_CHAR}"
)
_QUESTION_NUMBER = rf"(?:問題?{_NUMBER}|第{_NUMBER}問|{_NUMBER}問[目め])"
# 番号の直後、または「空欄に入る語は」のような説明の直後が解答欄。
_ITEM_NUMBER = (
    rf"(?:{_QUESTION_NUMBER}|{_ORDINAL}|{_NUMBER}番|第{_NUMBER})"
    r"(?:[、，,：:\s]*+(?:の[^、，,。．：:\s「『]+|[^、，,。．：:\s「『]*[はが]|も))?"
    r"(?:[、，,：:\s]+|(?<=[はがも]))"
)
_EXPLICIT_LIST_RE = re.compile(rf"{_LIST_LABEL}|次の{_NUMBER}")
_CHOICE_PROMPT_RE = re.compile(r"[^。．！？!?]*(?:どちら|どっち|いずれ|選[ばびぶべぼん])")
# 番号と次の番号の間、または一文を占める語を削ると、答えが空になる。
_ANSWER = (
    rf"(?:{_ITEM_NUMBER}(?:{_FILLER_ALT})(?=\s*(?:[。．]|$)"
    rf"|{_LIST_SEP}(?:{_ITEM_NUMBER}|{_TOPIC_CHAR}*{_INDEXED_LABEL}{_REPLY_SEP}))"
    rf"|(?:^|(?<=[。．]))\s*(?:{_FILLER_ALT})\s*(?=[。．]|$))"
)
_HEADING_SEP = r"、，,。．：:！？!?・\s"
_HEADING_SEP_RE = re.compile(rf"[{_HEADING_SEP}]")
_LIST_HEADING_RE = re.compile(
    rf"{_QUOTE}|(?P<answer>{_ANSWER})|(?:"
    rf"(?:{_LIST_LABEL}[はを])?(?:次の)?(?<!第)(?<!{_NUMBER_CHAR})(?P<size>{_NUMBER}){_LIST_COUNTER}(?![目め])"
    rf"[^{_HEADING_SEP}「『]*+"
    rf"|{_LIST_LABEL}は?)[{_HEADING_SEP}]+"
)

# 「あの」自体を読む列挙・引用と区別できる場合だけ除く。
# 「質問は…」「地図を…」のように名詞と助詞で始まる一節か、「あの人…」への言い直しに限る。
_NOUN_CHAR = r"[一-龠々ァ-ヶー]"
# 片仮名で読むこそあどの物・人・方向・場所の指示語は、助詞の前でも項目として残す。
_DEMONSTRATIVE = r"(?:[コソアド](?:レ(?:ラ)?|イツ(?:ラ)?|チラ|ッチ)|[コソド]コ|アソコ)"
_LEADING_ANO_RE = re.compile(
    rf"^あの[、，,\s]+(?!{_DEMONSTRATIVE}[はがを])"
    rf"(?=(?:{_NOUN_CHAR}+[はがを]|あの{_NOUN_CHAR})[^、，,。．…・\s「『！？!?]+[。．！？!?]?$)"
)


def _item_count(number: str) -> int:
    total = digits = 0
    for ch in number:
        if ch in "十百":
            total += (digits or 1) * (10 if ch == "十" else 100)
            digits = 0
        else:
            digit = int(ch) if ch.isdecimal() else "零一二三四五六七八九".index(ch.replace("〇", "零"))
            digits = digits * 10 + digit
    return total + digits


def _announced_list_end(text: str, heading: re.Match[str]) -> int | None:
    if heading["answer"]:
        return heading.end()
    size = _item_count(heading["size"]) if heading["size"] else None
    # 個数の後で一度区切り、指示を続けることがある。動詞や語尾で境界を決めない。
    may_continue = size is not None and not heading[0].rstrip().endswith(("。", "．", "！", "？", "!", "?"))
    words: list[str] = []
    end = len(text)
    for item in _LIST_ITEM_RE.finditer(text, heading.end()):
        if item[0] in ("。", "．"):
            if may_continue and not any(word in FILLERS for word in words):
                words.clear()
                may_continue = False
                continue
            end = item.end()
            break
        if item[0] not in _CONNECTORS:
            words.append(item[0])
    if not any(word in FILLERS for word in words):
        return None
    # 文の途中の数量は、次の文の普通の言い淀みだけを根拠に見出しにしない。
    embedded = heading.start() > 0 and not _HEADING_SEP_RE.match(text, heading.start() - 1)
    if (size is not None and embedded and not _EXPLICIT_LIST_RE.search(heading[0])
            and sum(word not in FILLERS for word in words) < 2):
        return None
    if len(words) == 1:
        return end
    if size is not None:
        # 明示された末尾の項目に含まれない言い淀みは保護しない。
        if not size or len(words) < size:
            return None
        if len(words) > size and (not may_continue or any(word in FILLERS for word in words[:-size])):
            return None
    elif _LIST_END_RE.search(words[-1]):
        return None
    elif (
        sum(word not in FILLERS for word in words) < 2
        and words[-1] not in FILLERS
        and not _CHOICE_PROMPT_RE.match(text, end)
    ):
        # 末尾の独立した返事や、直後の選択指示がない場合は通常の言い淀みを除く。
        return None
    return end


def _strip_around_announced_lists(text: str) -> str | None:
    parts: list[str] = []
    offset = 0
    for heading in _LIST_HEADING_RE.finditer(text):
        if heading.start() < offset or heading[0].startswith(("「", "『")):
            continue
        end = _announced_list_end(text, heading)
        if end is None:
            continue
        if offset < heading.start():
            prefix = _TRAILING_FILLERS_RE.sub("", text[offset:heading.start()])
            split = len(prefix.rstrip())
            parts.append(strip_fillers_for_mt(prefix[:split]) + prefix[split:])
        parts.append(text[heading.start():end])
        offset = end
    if not parts:
        return None
    parts.append(strip_fillers_for_mt(text[offset:]))
    return "".join(parts)


def _strip_around_lists(text: str) -> str | None:
    parts = []
    offset = 0
    for count in _QUOTE_OR_LIST_END_RE.finditer(text):
        if count[0].startswith(("「", "『")):
            continue
        previous: list[re.Match[str]] = []
        items: list[re.Match[str]] = []
        for item in _LIST_ITEM_RE.finditer(text, offset, count.start()):
            if item[0] in ("。", "．"):
                previous, items = items, []
            else:
                items.append(item)
        if not items:
            continue
        # 「以上の三つ」等は直前の一文を指す。実際に読み上げた項目数と照合する。
        if (
            count["size"] and previous and len(items) == 1
            and (items[0][0] in ("以上", "上記") or _REFERENCE_RE.fullmatch(items[0][0]))
            and len(previous) == _item_count(count["size"])
        ):
            items = previous
        # 「の」を省いた数量は、直前にその数の項目がそろった時だけ列挙として扱う。
        if count["size"] and not count[0].startswith("の"):
            available = len(items) - int(items[0][0].endswith("は"))
            if not 2 <= _item_count(count["size"]) <= available:
                continue
        if count["source"]:
            # 「から」の後の条件や動詞には依存せず、直前に選択肢が並んでいるかを見る。
            # 「先生は、えっと、明日から」の話題や「ここから」の起点は数えない。
            if _FROM_TOPIC_RE.fullmatch(items[-1][0]):
                continue
            choices = items[1:] if items[0][0].endswith("は") else items
            if sum(item[0] not in FILLERS and item[0] not in _CONNECTORS for item in choices) < 2:
                continue
            size = len(items)
        elif (
            count["size"] and _DEICTIC_WORD_RE.fullmatch(items[-1][0])
            and _item_count(count["size"]) == len(items)
        ):
            # 「まあ、あれの二語」では「あれ」自体も数に入る。
            size = len(items)
        elif _REFERENCE_RE.fullmatch(items[-1][0]):
            # 「この三文字」等は列挙の後に続く説明。参照先の始点は個数から逆算できない。
            items.pop()
            size = len(items)
        elif _INSTRUCTION_RE.match(text, items[-1].start()):
            continue
        elif count["ordinal"]:
            # 序数は列内の位置を指し、列の長さは指定しない。
            size = len(items)
        else:
            # 個数は組の大きさも表す。総数の明示と、言い淀みを除いた独立項目の数が
            # 一致したときに限り、文頭または数量を含まない話題の直後を除く。
            size = len(items)
            total = _item_count(count["size"])
            first_candidate = 1 if items[0][0].endswith("は") and not _NUMBER_RE.search(items[0][0]) else 0
            if (
                2 <= total < size - first_candidate
                and _TOTAL_END_RE.match(text, count.end())
                and "の" not in items[-1][0]
                and all(item[0] in FILLERS for item in items[first_candidate:-total])
                and all(item[0] not in FILLERS and item[0] not in _CONNECTORS for item in items[-total:])
            ):
                size = total
        if not 2 <= size <= len(items):
            continue
        first = items[-size].start()
        prefix = _TRAILING_FILLERS_RE.sub("", text[offset:first])
        end = len(prefix.rstrip())
        parts.append(strip_fillers_for_mt(prefix[:end]) + prefix[end:])
        parts.append(text[first:count.end()])
        offset = count.end()
    if not parts:
        return None
    suffix = text[offset:].lstrip()
    parts.append(text[offset:len(text) - len(suffix)] + strip_fillers_for_mt(suffix))
    return "".join(parts)


def _keep_separator(match: re.Match[str]) -> str:
    before_sep, after_sep = match.groups()
    if after_sep is None:
        return match[0]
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
    initial = match and _HEADING_INITIAL_RE.search(cleaned)
    heading = initial and _LIST_HEADING_CUE_RE.search(cleaned)
    if heading:
        announced = _strip_around_announced_lists(cleaned)
        if announced is not None:
            return announced
    if match and (heading or (initial and "の" in cleaned) or "から" in cleaned) and _LIST_END_RE.search(cleaned):
        result = _strip_around_lists(cleaned)
        if result is not None:
            return result
    if match and _KANJI_CLAUSE_RE.match(cleaned, match.end()):
        start, end = match.span()
        if not start:
            cleaned = cleaned[end:]
            match = _CANDIDATE_RE.search(cleaned)
            if not match:
                return cleaned
        # 文中でも、引用外の候補が一つで直後が通常の節なら、直前の区切りをそのまま残せる。
        elif (
            cleaned[start - 1] in "、，,。．…" and match[1] in ("、", "，", ",")
            and "「" not in cleaned and "『" not in cleaned and cleaned[:2] != "あの"
            and not _CANDIDATE_RE.search(cleaned, end)
            # 解答の見出しや連続した区切りの直後だけ、次の設問まで調べる。
            and (
                start < 2
                or (
                    (prior := cleaned[start - 2]) not in _REPLY_CUES and not prior.isspace()
                    # 「空欄ア、」のように見出しと区切りで最低4文字必要。
                    and (start < 4 or not cleaned.endswith(_LETTER_LABEL_PREFIXES, 0, start - 2))
                )
                or (not cleaned.endswith("です", 0, start - 1) and not _NEXT_TOPIC_RE.match(cleaned, end))
            )
        ):
            return cleaned[:start] + cleaned[end:]
    if match and _WORD_LIST_RE.fullmatch(cleaned):
        return text_ja
    while match:
        updated = _REMAINING_RE.sub(_keep_separator, cleaned)
        if updated == cleaned:
            break
        cleaned = updated.strip()
        match = _CANDIDATE_RE.search(cleaned)

    if intro := _LEADING_ANO_RE.match(cleaned):
        clause = cleaned[intro.end():]
        if "の" in clause and _LIST_END_RE.search(clause):
            return cleaned
        return clause
    if cleaned != text_ja and (not cleaned or _PUNCT_ONLY_RE.match(cleaned) or cleaned in FILLERS):
        return text_ja
    return cleaned
