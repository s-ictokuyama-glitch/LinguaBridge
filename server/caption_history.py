"""確定字幕の採番と再接続用の履歴。"""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime

@dataclass
class Translation:
    lang: str
    text: str
    engine: str
    mt_ms: int


@dataclass
class Utterance:
    """確定した Turn（字幕カード1枚）。履歴・記録・翻訳ジョブの単位。"""

    seq: int
    t_start: float
    t_end: float
    text_ja: str
    asr_ms: int  # 構成 Segment の合計（morph では複数回ぶん）
    created_at: datetime = field(default_factory=lambda: datetime.now().astimezone())
    translations: dict[str, Translation] = field(default_factory=dict)
    segments: int = 1  # 連結した Segment 数（1 なら連結なし）
    vad_wait_ms: int = 0
    context_ja: tuple[str, ...] = field(default=(), repr=False)
    # 切替訳の配信前に切断されたときだけ、再参加への引継ぎを残す。
    interrupted_switches: Counter[str] = field(default_factory=Counter, repr=False, compare=False)
    # 終了後の履歴配信で共有する。授業記録の translations と分離する。
    replay_translations: dict[str, Translation] = field(default_factory=dict, repr=False, compare=False)


class CaptionHistory:
    def __init__(self, maxlen: int = 50, *, context_utterances: int = 0) -> None:
        self._entries: deque[Utterance] = deque(maxlen=maxlen)
        # 再送範囲が移動しても確定時の文脈は変えない。発話同士を連結せず原文だけを持つ。
        self._previous: deque[str] = deque(maxlen=context_utterances)
        self._seq = 0

    @property
    def seq_head(self) -> int:
        return self._seq

    @property
    def history_from(self) -> int:
        return self._entries[0].seq if self._entries else self._seq + 1

    def append(
        self,
        *,
        t_start: float,
        t_end: float,
        text_ja: str,
        asr_ms: int,
        segments: int = 1,
        vad_wait_ms: int = 0,
    ) -> Utterance:
        self._seq += 1
        utterance = Utterance(
            self._seq,
            t_start,
            t_end,
            text_ja,
            asr_ms,
            segments=segments,
            vad_wait_ms=vad_wait_ms,
            context_ja=tuple(self._previous),
        )
        self._previous.append(text_ja)
        self._entries.append(utterance)
        return utterance

    def since(self, last_seq: int) -> list[Utterance]:
        return [entry for entry in self._entries if entry.seq > last_seq]

    def clear(self) -> None:
        self._entries.clear()
        self._previous.clear()
        self._seq = 0
