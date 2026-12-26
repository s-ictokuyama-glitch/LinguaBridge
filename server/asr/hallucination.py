"""ASR 幻覚フィルタ（plan.md E-04 / #269）。

無音・雑音区間で ASR が生成しがちな定型文・反復ループ・異常文字密度を配信前に遮断する。
Whisper の信頼度メトリクスに加え、ONNX / Transducer 系などメトリクスを返さないエンジンでも
働くテキストベースの検査（圧縮率・反復ループ・記号のみ・異常文字速度・不明トークン除去）を備える。
方針は「授業内容を落とさない」（E-05）とのバランスで、閾値は保守的に保つ。
"""

from __future__ import annotations

import re
import zlib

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
_CLAUSE_BREAK = re.compile(r"[。、！？!?]+")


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


def _text_compression_ratio(text: str) -> float | None:
    utf8 = text.encode("utf-8")
    if len(utf8) < TEXT_COMPRESSION_MIN_BYTES:
        return None
    return len(utf8) / len(zlib.compress(utf8))


def _is_numbered_list(text: str) -> bool:
    """同じ文型に毎回異なる数値を入れた列挙は、圧縮率が高くても反復とみなさない。"""
    clauses = [_normalize(part) for part in _CLAUSE_BREAK.split(text) if part.strip()]
    if len(clauses) > 1:
        if not _DIGIT_PATTERN.search(clauses[0]):  # 列挙前の導入句
            clauses = clauses[1:]
        if len(clauses) < 2 or len(set(clauses)) != len(clauses):
            return False
        templates = {tuple(_DIGIT_PATTERN.split(clause)) for clause in clauses}
        return len(templates) == 1

    # 句読点を出さないエンジンでは、隣り合う数値の間の文型を照合する。
    norm = clauses[0]
    numbers = _DIGIT_PATTERN.findall(norm)
    if len(numbers) < 2 or len(set(numbers)) != len(numbers):
        return False
    parts = _DIGIT_PATTERN.split(norm)
    # 数値と数値の間には、前の文の末尾と次の文の先頭が並ぶ。
    between = parts[-1] + parts[0]
    return all(part == between for part in parts[1:-1])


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
        return "repetition_loop"
    text_ratio = _text_compression_ratio(cleaned)
    if (
        text_ratio is not None
        and text_ratio > TEXT_COMPRESSION_RATIO_LIMIT
        and not _is_numbered_list(cleaned)
    ):
        return f"text_compression_ratio={text_ratio:.2f}"
    if audio_s is not None and audio_s > 0:
        # アラビア数字は発話長に対して文字数が膨らみやすいため除外して文字速度を見る
        linguistic = _DIGIT_PATTERN.sub("", norm)
        if len(linguistic) >= MIN_CPS_CHECK_CHARS:
            cps = len(linguistic) / audio_s
            if cps > MAX_CHARS_PER_SECOND:
                return f"chars_per_second={cps:.1f}"
    return None
