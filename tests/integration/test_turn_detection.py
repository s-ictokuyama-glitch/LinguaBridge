"""turn 戦略が字幕カードの粒度を変えることのWS境界テスト（#27）。

同じ音声列を `simple` と `morph` に流し、**外から見える結果**（生徒に届く
caption の枚数と原文）が設計どおりに変わることを確認する。

音声列: 「今日は天気がいいですね。」(3000) → 600ms の間 → 「光合成には日光が必要です。」(2000)

`600ms` は simple の min_silence_ms(500) 以上なので現行は必ず2枚に割る。
morph では check_silence_ms(320) 以上・force_silence_ms(640) 未満なので、
**Segment は割れるが Turn は割ってはいけない**位置。前半は `〜ですね` で終わるため
継続クラスになり、後半の句点で1枚に確定するのが期待動作。
"""

from __future__ import annotations

import asyncio
import threading

import numpy as np
import pytest

from server import ws_protocol as proto
from server.asr.base import ASREngine, ASRResult
from server.asr.fake_engine import FakeASREngine
from server.config import TurnConfig, TurnMorphConfig
from server.main import create_app
from server.mt.fake_engine import FakeTranslationEngine
from server.pipeline import Pipeline
from server.publication import Publication
from server.roster import Roster
from tests.helpers import (
    JOIN_CODE,
    TEACHER_CODE,
    RecordingSocket,
    TestClient,
    chunks,
    join_student,
    join_teacher,
    make_ws_test_config,
    silence_pcm,
    speech_pcm,
    start_session,
    wait_for,
)

CONTINUING = FakeASREngine.PHRASES[3000]  # 「今日は天気がいいですね。」= 継続クラス
TERMINAL = FakeASREngine.PHRASES[2000]  # 「光合成には日光が必要です。」= StrongEnd


def make_app(turn: TurnConfig):
    config = make_ws_test_config()
    config.turn = turn
    return create_app(
        config, Publication(config.server),
        asr_engine=FakeASREngine(),
        mt_engine=FakeTranslationEngine(["en", "zh"]),
        join_code=JOIN_CODE, teacher_code=TEACHER_CODE,
    )


def send_two_segments_with_a_short_gap(teacher) -> None:
    """simple は割り morph は割らない長さ（500ms 以上 640ms 未満）の間を挟んだ2発話。"""
    pcm = np.concatenate(
        [
            speech_pcm(3000, 0.6),
            silence_pcm(0.6),  # simple: 分割 / morph: Segment だけ分割
            speech_pcm(2000, 0.6),
            silence_pcm(1.2),
        ]
    )
    for chunk in chunks(pcm):
        teacher.send_bytes(chunk)


def captions(turn: TurnConfig, lang: str = "en") -> list[proto.Caption]:
    app = make_app(turn)
    with TestClient(app) as client:
        with (
            client.websocket_connect("/ws") as teacher,
            client.websocket_connect("/ws") as student,
        ):
            join_student(student, lang)
            join_teacher(teacher)
            start_session(teacher)
            wait_for(student, proto.SessionStateMsg, state="live")
            send_two_segments_with_a_short_gap(teacher)
            frames: list[proto.ServerMessage] = []
            wait_for(student, proto.Caption, received=frames)
            teacher.send_json({"type": "control", "action": "end"})
            wait_for(student, proto.SessionStateMsg, state="ended", received=frames)
            return [msg for msg in frames if isinstance(msg, proto.Caption)]


def test_simple_splits_at_every_silence():
    """既定の simple は #27 以前と同じく、無音長だけで2枚に割る。"""
    cards = captions(TurnConfig(strategy="simple"))
    assert [c.ja for c in cards] == [CONTINUING, TERMINAL]
    assert [c.seq for c in cards] == [1, 2]


def test_morph_merges_across_a_mid_sentence_gap():
    """morph は継続クラスの Segment を次と連結し、字幕カードを1枚にする。"""
    cards = captions(TurnConfig(strategy="morph"))
    assert len(cards) == 1
    assert cards[0].ja == CONTINUING + TERMINAL
    assert cards[0].seq == 1
    # 生徒に届く訳文も連結後の1件（＝ Hy-MT2 の呼び出しが1回で済む）
    assert cards[0].text == f"[en] {CONTINUING + TERMINAL}"


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_morph_delivers_separate_captions_at_coincident_deadlines(lang):
    turn = TurnConfig(strategy="morph", morph=TurnMorphConfig(check_silence_ms=550, force_silence_ms=600))
    cards = captions(turn, lang)
    assert [(c.seq, c.ja, c.text) for c in cards] == [
        (1, CONTINUING, f"[{lang}] {CONTINUING}"),
        (2, TERMINAL, f"[{lang}] {TERMINAL}"),
    ]


def test_asr_failure_flushes_pending_turn_instead_of_fusing_across_gap():
    """ASR 失敗を挟んだとき、保留中の前発話が後続の無関係な発話と連結されない（#269）。"""

    class FlakyASR(ASREngine):
        def __init__(self) -> None:
            self._count = 0

        def transcribe(self, pcm16: np.ndarray, sample_rate: int) -> ASRResult:
            self._count += 1
            if self._count == 1:
                return ASRResult(text="この化学反応式の左側と右側で")
            if self._count == 2:
                raise RuntimeError("injected ASR error")
            return ASRResult(text="次のページを開いてください。")

    config = make_ws_test_config()
    config.turn = TurnConfig(strategy="morph")
    app = create_app(
        config,
        Publication(config.server),
        asr_engine=FlakyASR(),
        mt_engine=FakeTranslationEngine(["en"]),
        join_code=JOIN_CODE,
        teacher_code=TEACHER_CODE,
    )
    pcm = np.concatenate(
        [
            speech_pcm(3000, 0.6),
            silence_pcm(0.6),
            speech_pcm(2000, 0.6),
            silence_pcm(0.6),
            speech_pcm(1000, 0.6),
            silence_pcm(1.2),
        ]
    )
    with TestClient(app) as client:
        with (
            client.websocket_connect("/ws") as teacher,
            client.websocket_connect("/ws") as student,
        ):
            join_student(student, "en")
            join_teacher(teacher)
            start_session(teacher)
            wait_for(student, proto.SessionStateMsg, state="live")
            for chunk in chunks(pcm):
                teacher.send_bytes(chunk)
            frames: list[proto.ServerMessage] = []
            wait_for(student, proto.Caption, seq=2, received=frames)
            teacher.send_json({"type": "control", "action": "end"})
            wait_for(student, proto.SessionStateMsg, state="ended", received=frames)
            cards = [msg for msg in frames if isinstance(msg, proto.Caption)]
    assert [c.ja for c in cards] == [
        "この化学反応式の左側と右側で",
        "次のページを開いてください。",
    ]


def test_asr_backlog_drop_flushes_pending_turn_instead_of_fusing_across_gap():
    """ASR バックログ溢れで音声が破棄されたとき、保留中の前発話が破棄後の発話と連結されない（#269）。"""

    class SlowSequencedASR(ASREngine):
        def __init__(self) -> None:
            self.first_entered = threading.Event()
            self.release_first = threading.Event()
            self._calls = 0

        def transcribe(self, pcm16: np.ndarray, sample_rate: int) -> ASRResult:
            self._calls += 1
            if self._calls == 1:
                self.first_entered.set()
                self.release_first.wait(timeout=5)
                return ASRResult(text="まず実験の準備として")
            return ASRResult(text="結果を確認しましょう。")

    async def scenario() -> list[str]:
        config = make_ws_test_config()
        config.turn = TurnConfig(strategy="morph")
        config.limits.asr_queue_seconds = 1.5
        asr = SlowSequencedASR()
        roster = Roster(config.limits)
        pipeline = Pipeline(roster, config, asr, FakeTranslationEngine(["en"]))
        teacher = RecordingSocket()
        student = RecordingSocket()
        await roster.add(teacher, "teacher")
        await roster.add(student, "student", "en")
        await pipeline.start()
        try:
            await pipeline.set_accepting_audio(True)
            # Segment 1 (1.0s) enters ASR and blocks; 0.6s gap closes Segment 1 without TurnBoundary
            for chunk in chunks(np.concatenate([speech_pcm(3000, 1.0), silence_pcm(0.6)])):
                await pipeline.feed_audio(chunk)
            await asyncio.to_thread(asr.first_entered.wait, 5)
            # Segment 2 (1.0s) exceeds asr_queue_seconds=1.5 while Segment 1 is active -> Dropped + FlushTurn!
            for chunk in chunks(np.concatenate([speech_pcm(2000, 1.0), silence_pcm(0.6)])):
                await pipeline.feed_audio(chunk)
            assert pipeline.asr_dropped_segments == 1
            asr.release_first.set()
            await pipeline.drain(timeout=5)
            # Segment 3 arrives after recovery
            for chunk in chunks(np.concatenate([speech_pcm(1000, 0.8), silence_pcm(1.2)])):
                await pipeline.feed_audio(chunk)
            await pipeline.drain(timeout=5)
            return [m["ja"] for m in teacher.sent if m.get("type") == "asr_final"]
        finally:
            asr.release_first.set()
            await pipeline.stop()

    finals = asyncio.run(scenario())
    assert finals == ["まず実験の準備として", "結果を確認しましょう。"]


def test_unknown_tokens_are_sanitized_before_delivery():
    """<unk> 等の不明トークンは配信前に除去される（#269）。"""

    class UnkASR(ASREngine):
        def transcribe(self, pcm16: np.ndarray, sample_rate: int) -> ASRResult:
            return ASRResult(text="光合成 <unk> について\ufffd学びます。")

    config = make_ws_test_config()
    config.turn = TurnConfig(strategy="morph")
    app = create_app(
        config,
        Publication(config.server),
        asr_engine=UnkASR(),
        mt_engine=FakeTranslationEngine(["en"]),
        join_code=JOIN_CODE,
        teacher_code=TEACHER_CODE,
    )
    pcm = np.concatenate([speech_pcm(2000, 0.8), silence_pcm(1.2)])
    with TestClient(app) as client:
        with (
            client.websocket_connect("/ws") as teacher,
            client.websocket_connect("/ws") as student,
        ):
            join_student(student, "en")
            join_teacher(teacher)
            start_session(teacher)
            wait_for(student, proto.SessionStateMsg, state="live")
            for chunk in chunks(pcm):
                teacher.send_bytes(chunk)
            caption = wait_for(student, proto.Caption, seq=1)
    assert caption.ja == "光合成 について学びます。"


def test_asr_timeout_flushes_pending_turn_instead_of_fusing_across_gap():
    """ASR タイムアウトを挟んだとき、保留中の前発話が後続の無関係な発話と連結されない（#269）。"""

    class TimeoutOnSecondASR(ASREngine):
        def __init__(self) -> None:
            self.second_entered = threading.Event()
            self.release_second = threading.Event()
            self._calls = 0

        def transcribe(self, pcm16: np.ndarray, sample_rate: int) -> ASRResult:
            self._calls += 1
            if self._calls == 1:
                return ASRResult(text="この実験の前提として")
            if self._calls == 2:
                self.second_entered.set()
                self.release_second.wait(timeout=5)
                return ASRResult(text="遅れて返った文。")
            return ASRResult(text="まとめに入ります。")

    async def scenario() -> tuple[list[str], list[dict]]:
        config = make_ws_test_config()
        config.turn = TurnConfig(strategy="morph")
        config.limits.asr_timeout_s = 0.05
        asr = TimeoutOnSecondASR()
        roster = Roster(config.limits)
        pipeline = Pipeline(roster, config, asr, FakeTranslationEngine(["en"]))
        teacher = RecordingSocket()
        student = RecordingSocket()
        await roster.add(teacher, "teacher")
        await roster.add(student, "student", "en")
        await pipeline.start()
        try:
            await pipeline.set_accepting_audio(True)
            for chunk in chunks(
                np.concatenate([speech_pcm(3000, 0.6), silence_pcm(0.6), speech_pcm(2000, 0.6), silence_pcm(0.6)])
            ):
                await pipeline.feed_audio(chunk)
            await asyncio.to_thread(asr.second_entered.wait, 5)
            await asyncio.sleep(0.15)
            asr.release_second.set()
            config.limits.asr_timeout_s = 5.0
            for chunk in chunks(np.concatenate([speech_pcm(1000, 0.6), silence_pcm(1.2)])):
                await pipeline.feed_audio(chunk)
            await pipeline.drain(timeout=5)
            finals = [m["ja"] for m in teacher.sent if m.get("type") == "asr_final"]
            return finals, teacher.sent
        finally:
            asr.release_second.set()
            await pipeline.stop()

    finals, teacher_msgs = asyncio.run(scenario())
    assert finals == ["この実験の前提として", "まとめに入ります。"]
    assert any(m.get("code") == "asr_timeout" for m in teacher_msgs)


def test_long_continuous_utterance_delivers_completed_sentence_early():
    """12秒超の長発話に文末記号が含まれる場合、後続を待たず文末までを先行配信する（#269）。"""

    class LongSentenceASR(ASREngine):
        def __init__(self) -> None:
            self._calls = 0

        def transcribe(self, pcm16: np.ndarray, sample_rate: int) -> ASRResult:
            self._calls += 1
            if self._calls == 1:
                return ASRResult(text="光合成は葉緑体で行われます。次の図を見て")
            return ASRResult(text="確認しましょう。")

    async def scenario() -> tuple[list[str], list[str]]:
        config = make_ws_test_config()
        config.turn = TurnConfig(strategy="morph", morph=TurnMorphConfig(early_turn_s=12.0))
        roster = Roster(config.limits)
        pipeline = Pipeline(roster, config, LongSentenceASR(), FakeTranslationEngine(["en"]))
        teacher = RecordingSocket()
        student = RecordingSocket()
        await roster.add(teacher, "teacher")
        await roster.add(student, "student", "en")
        await pipeline.start()
        try:
            await pipeline.set_accepting_audio(True)
            # 12.5s speech + 0.6s gap (< force_silence_ms=1000ms): triggers early_sentence split
            for chunk in chunks(np.concatenate([speech_pcm(2000, 12.5), silence_pcm(0.6)])):
                await pipeline.feed_audio(chunk)
            await pipeline.drain(timeout=5)
            early_finals = [m["ja"] for m in teacher.sent if m.get("type") == "asr_final"]
            # Follow-up clause merges with the retained remainder
            for chunk in chunks(np.concatenate([speech_pcm(1000, 0.8), silence_pcm(1.2)])):
                await pipeline.feed_audio(chunk)
            await pipeline.drain(timeout=5)
            all_finals = [m["ja"] for m in teacher.sent if m.get("type") == "asr_final"]
            return early_finals, all_finals
        finally:
            await pipeline.stop()

    early_finals, all_finals = asyncio.run(scenario())
    assert early_finals == ["光合成は葉緑体で行われます。"]
    assert all_finals == ["光合成は葉緑体で行われます。", "次の図を見て確認しましょう。"]
