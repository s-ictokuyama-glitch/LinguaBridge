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

import numpy as np
import pytest

from server import ws_protocol as proto
from server.publication import Publication
from server.asr.fake_engine import FakeASREngine
from server.config import TurnConfig, TurnMorphConfig
from server.main import create_app
from server.mt.fake_engine import FakeTranslationEngine
from tests.helpers import (
    JOIN_CODE,
    TEACHER_CODE,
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
