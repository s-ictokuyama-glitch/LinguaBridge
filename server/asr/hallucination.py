"""ASR 幻覚フィルタ（plan.md E-04 / #269）。

無音・雑音区間で ASR が生成しがちな定型文・反復ループ・異常文字密度を配信前に遮断する。
Whisper の信頼度メトリクスに加え、ONNX / Transducer 系などメトリクスを返さないエンジンでも
働くテキストベースの検査（圧縮率・反復ループ・記号のみ・異常文字速度・不明トークン除去）を備える。
方針は「授業内容を落とさない」（E-05）とのバランスで、閾値は保守的に保つ。
"""

from __future__ import annotations

import re
import zlib
from itertools import pairwise

from server.asr.base import ASRResult

NO_SPEECH_PROB_LIMIT = 0.6
COMPRESSION_RATIO_LIMIT = 2.4  # 反復生成（同語連発）の検出
AVG_LOGPROB_LIMIT = -1.0  # Whisper の logprob_threshold と同値

# エンジン非依存のテキスト基準閾値（授業コーパス実測: 単文〜10文連結で最大 1.72、反復ループは 3.6+）
TEXT_COMPRESSION_MIN_BYTES = 36
TEXT_COMPRESSION_RATIO_LIMIT = 2.8
SINGLE_CHAR_RUN_LIMIT = 10
MIN_CPS_CHECK_CHARS = 15
MAX_CHARS_PER_SECOND = 28.0

# 無音・雑音で ASR モデルが生成しやすい定型フレーズ（正規化後の完全一致）
KNOWN_HALLUCINATIONS = frozenset(
    {
        "ご視聴ありがとうございました",
        "ご清聴ありがとうございました",
        "チャンネル登録お願いします",
        "チャンネル登録よろしくお願いします",
        "最後までご視聴いただきありがとうございました",
        "おやすみなさい",
        "字幕は自動生成です",
        "thankyouforwatching",
    }
)

_UNKNOWN_TOKEN_PATTERN = re.compile(r"(?:<unk>|\[unk\]|\ufffd|⁇)+", re.IGNORECASE)
_SPACE_RUN_PATTERN = re.compile(r"[ \t]{2,}")
_STRIP_PATTERN = re.compile(r"[\s。、．，!！?？・…〜~\-\.「」『』（）()［］\[\]【】\"'”’_/:;：；]+")
_SINGLE_CHAR_RUN_PATTERN = re.compile(rf"([^\d])\1{{{SINGLE_CHAR_RUN_LIMIT - 1},}}")
_REPETITION_MOTIF_PATTERN = re.compile(r"(.{1,6})\1{5,}")
_DIGIT_PATTERN = re.compile(r"\d+")
_ANSWER_LABEL = re.compile(r"[〇零一二三四五六七八九十百千万億兆]+|[a-zａ-ｚ0-9０-９]+")


def sanitize_asr_text(text: str) -> str:
    """不明トークン（<unk>, [UNK], U+FFFD, ⁇）と過剰な連続空白を取り除く。"""
    cleaned = _UNKNOWN_TOKEN_PATTERN.sub("", text)
    cleaned = _SPACE_RUN_PATTERN.sub(" ", cleaned)
    return cleaned.strip()


def _normalize(text: str) -> str:
    return _STRIP_PATTERN.sub("", text).lower()


def _is_repetition_loop(norm: str) -> bool:
    if _SINGLE_CHAR_RUN_PATTERN.search(norm):
        return True
    for match in _REPETITION_MOTIF_PATTERN.finditer(norm):
        if match.group(1).isdigit():
            continue
        if len(match.group(0)) / len(norm) >= 0.75:
            return True
    return False


def _is_answer_list(distinct: set[str], width: int) -> bool:
    if all(_ANSWER_LABEL.fullmatch(item) for item in distinct):
        return True
    # 「エービー、エー、ビー」のように一周期とその両部分が独立した項目なら、表記を問わず一問ずつ数える。
    whole = max(distinct, key=len)
    return len(whole) == width and any(
        distinct == {whole, whole[:i], whole[i:]} for i in range(1, width)
    )


def _has_distinct_short_items(text: str, norm: str) -> bool:
    """短い反復の前後に別の解答や号令があれば、読点がなくても残す。"""
    for width in range(1, min(6, len(norm) // 3) + 1):
        if norm[width:] == norm[:-width]:
            break
    else:
        return norm not in (norm + norm)[1:-1]

    items = [part.lower() for part in _STRIP_PATTERN.split(text) if part]
    distinct = set(items)
    if len(distinct) < 3:
        return False
    # 音列だけは折り返しの重複を一拍にまとめる。解答は隣り合っても別の設問として残す。
    if not _is_answer_list(distinct, width):
        if any(len(item) % width for item in distinct):
            return False
        if len(items) % 2 == 0 and items == items[::-1]:
            items.pop(len(items) // 2)
        if any(a == b for a, b in pairwise(items)):
            return False
    # 同じ項目列が2周以上あれば、区切りを含む前半が1周期後にも現れる。
    # その分ずらして末尾まで一致すれば、最後の周が途中でもループとする。
    grouped = "、" + "、".join(items) + "、"
    half = (len(grouped) + 1) // 2
    shift = grouped.find(grouped[:half], 1)
    return shift < 0 or grouped[shift:] != grouped[:-shift]


def _text_compression_ratio(text: str) -> float | None:
    utf8 = text.encode("utf-8")
    if len(utf8) < TEXT_COMPRESSION_MIN_BYTES:
        return None
    return len(utf8) / len(zlib.compress(utf8))


def _is_repeated_phrase(norm: str) -> bool:
    """高圧縮でも、同じ語句の3回以上の連続が全体の75%以上を占める場合だけ除外する。"""
    # 反復の開始は先頭25%以内。25%〜50%の部分は、必ず1周期後にも現れる。
    size = len(norm)
    quarter = size // 4
    anchor = norm[quarter : 2 * quarter]
    pos = quarter
    while (pos := norm.find(anchor, pos + 1)) >= 0:
        period = pos - quarter
        if period * 3 > size:
            break
        # 同じ周期で一致する範囲を両端へ広げ、完結した繰り返しだけ数える。
        left, right = quarter, pos + quarter
        while left > 0 and norm[left - 1] == norm[left - 1 + period]:
            left -= 1
        while right < size and norm[right] == norm[right - period]:
            right += 1
        repeats = (right - left) // period
        if repeats >= 3 and repeats * period >= size - quarter:
            return True
    return False


def hallucination_reason(result: ASRResult, *, audio_s: float | None = None) -> str | None:
    """破棄すべきなら理由文字列を、配信してよいなら None を返す。"""
    cleaned = sanitize_asr_text(result.text)
    if not cleaned:
        return "empty"
    if result.no_speech_prob > NO_SPEECH_PROB_LIMIT:
        return f"no_speech_prob={result.no_speech_prob:.2f}"
    if result.compression_ratio > COMPRESSION_RATIO_LIMIT:
        return f"compression_ratio={result.compression_ratio:.2f}"
    if result.avg_logprob < AVG_LOGPROB_LIMIT:
        return f"avg_logprob={result.avg_logprob:.2f}"
    norm = _normalize(cleaned)
    if not norm:
        return "symbol_only"
    if norm in KNOWN_HALLUCINATIONS:
        return "known_phrase"
    if _is_repetition_loop(norm):
        if not _has_distinct_short_items(cleaned, norm):
            return "repetition_loop"
    elif (
        (text_ratio := _text_compression_ratio(cleaned)) is not None
        and text_ratio > TEXT_COMPRESSION_RATIO_LIMIT
        and _is_repeated_phrase(norm)
    ):
        # 長い同文ループでは、短い導入や結びがあっても列挙と見なさない。
        short_items = sum(0 < len(part) <= 6 for part in _STRIP_PATTERN.split(cleaned))
        if short_items < 3 or not _has_distinct_short_items(cleaned, norm):
            return f"text_compression_ratio={text_ratio:.2f}"
    if audio_s is not None and audio_s > 0:
        # アラビア数字は発話長に対して文字数が膨らみやすいため除外して文字速度を見る
        linguistic = _DIGIT_PATTERN.sub("", norm)
        if len(linguistic) >= MIN_CPS_CHECK_CHARS:
            cps = len(linguistic) / audio_s
            if cps > MAX_CHARS_PER_SECOND:
                return f"chars_per_second={cps:.1f}"
    return None
