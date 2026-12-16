"""Issue #271: 配信スループット最適化・言語切替飢餓解消・遅延スナップショット・発話中バックログ考慮・発話時刻。"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from server import ws_protocol as proto
from server.asr.base import ASRResult
from server.asr.fake_engine import FakeASREngine
from server.caption_delivery import CaptionDelivery
from server.config import AppConfig, Language, LimitsConfig, MtConfig
from server.delivery import ClientSender, encode_payload
from server.lesson import Lesson
from server.main import create_app
from server.mt.fake_engine import FakeTranslationEngine
from server.pipeline import Pipeline
from server.publication import Publication
from server.roster import Roster
from server.speaking import SpeakingSignal
from server.turn.assembler import Turn
from tests.helpers import (
    JOIN_CODE,
    PHRASE_1000,
    PHRASE_2000,
    RecordingSocket,
    TEACHER_CODE,
    TestClient,
    join_student,
    join_teacher,
    make_ws_test_config,
    send_utterance,
    start_session,
    utterance_bytes,
    wait_for,
)


class TextCapableSocket:
    """FastAPI/Starlette WebSocket と同様に send_text を持つソケット。"""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.json_calls = 0
        self.closed_with: int | None = None

    async def send_text(self, text: str) -> None:
        self.texts.append(text)

    async def send_json(self, data: object) -> None:
        self.json_calls += 1
        self.texts.append(json.dumps(data, ensure_ascii=False, separators=(",", ":")))

    async def close(self, code: int = 1000) -> None:
        self.closed_with = code


def test_client_sender_uses_send_text_for_encoded_payload_and_falls_back_to_send_json():
    async def scenario() -> None:
        text_ws = TextCapableSocket()
        json_ws = RecordingSocket()
        encoded = encode_payload({"type": "speaking", "on": True})

        s1 = ClientSender(text_ws, maxsize=8, send_timeout_s=1.0, close_code=1013)
        s2 = ClientSender(json_ws, maxsize=8, send_timeout_s=1.0, close_code=1013)
        try:
            assert s1.send(encoded) is True
            assert s2.send(encoded) is True
        finally:
            await s1.aclose()
            await s2.aclose()

        assert text_ws.json_calls == 0
        assert text_ws.texts == [encoded.text]
        assert text_ws.texts[0] is encoded.text
        assert json_ws.sent == [{"type": "speaking", "on": True}]

    asyncio.run(scenario())


def test_roster_broadcast_and_send_language_serialize_once(monkeypatch):
    async def scenario() -> None:
        dumps_calls = 0
        real_dumps = json.dumps

        def counting_dumps(*args, **kwargs):
            nonlocal dumps_calls
            dumps_calls += 1
            return real_dumps(*args, **kwargs)

        monkeypatch.setattr("server.delivery.json.dumps", counting_dumps)

        roster = Roster()
        en_sockets = [TextCapableSocket() for _ in range(5)]
        zh_sockets = [TextCapableSocket() for _ in range(3)]
        try:
            for ws in en_sockets:
                await roster.add(ws, "student", "en")
            for ws in zh_sockets:
                await roster.add(ws, "student", "zh")

            roster.send_language("en", {"type": "caption", "seq": 1, "text": "Hi"})
            assert dumps_calls == 1

            roster.broadcast({"type": "session", "state": "live"})
            assert dumps_calls == 2
        finally:
            await roster.aclose()

        assert all(ws.json_calls == 0 for ws in (*en_sockets, *zh_sockets))
        # 全英語生徒が同一の事前シリアライズ済み文字列インスタンスを受け取る
        first_en = en_sockets[0].texts[0]
        assert all(ws.texts[0] is first_en for ws in en_sockets)
        first_all = en_sockets[0].texts[1]
        assert all(ws.texts[1] is first_all for ws in en_sockets)
        assert all(ws.texts[0] is first_all for ws in zh_sockets)

    asyncio.run(scenario())


def test_caption_fanout_pre_encodes_once_per_language(monkeypatch):
    async def scenario() -> None:
        dumps_calls = 0
        real_dumps = json.dumps

        def counting_dumps(*args, **kwargs):
            nonlocal dumps_calls
            dumps_calls += 1
            return real_dumps(*args, **kwargs)

        monkeypatch.setattr("server.delivery.json.dumps", counting_dumps)

        config = make_ws_test_config()
        roster = Roster(config.limits)
        delivery = CaptionDelivery(
            roster, config, FakeTranslationEngine(["en", "zh"]),
            notify_overload=lambda code, msg: asyncio.sleep(0),
        )
        sockets = [TextCapableSocket() for _ in range(8)]
        delivery.start()
        try:
            for ws in sockets:
                await roster.add(ws, "student", "en")
            turn = Turn(PHRASE_1000, 0.0, 1.0, 10, time.monotonic(), 1, "strong_end")
            utterance = delivery.confirm(turn)
            await delivery.publish(utterance, closed_at=turn.closed_at)
            await delivery.drain(timeout=5.0)
        finally:
            await delivery.stop()
            await roster.aclose()

        assert dumps_calls == 1
        first_frame = sockets[0].texts[0]
        assert all(ws.json_calls == 0 and ws.texts == [first_frame] for ws in sockets)
        assert all(ws.texts[0] is first_frame for ws in sockets)
        parsed = json.loads(first_frame)
        assert parsed["created_at"] == utterance.created_at.isoformat()

    asyncio.run(scenario())


def test_language_switch_round_robin_avoids_starvation_and_cancels_replay():
    async def scenario() -> None:
        config = make_ws_test_config()
        config.languages.append(Language(code="ko", label="한국어"))
        roster = Roster(config.limits)
        delivery = CaptionDelivery(
            roster, config, FakeTranslationEngine(["en", "zh", "ko"]),
            notify_overload=lambda code, msg: asyncio.sleep(0),
        )
        order: list[tuple[str, int, str]] = []

        class TrackingSocket(RecordingSocket):
            def __init__(self, tag: str) -> None:
                super().__init__()
                self.tag = tag

            async def send_json(self, data: dict) -> None:
                if data.get("type") == "caption":
                    order.append((self.tag, data["seq"], data["lang"]))
                await super().send_json(data)

        ws_a, ws_b, ws_replay = TrackingSocket("A"), TrackingSocket("B"), TrackingSocket("R")
        delivery.start()
        try:
            client_a = await roster.add(ws_a, "student", "en")
            client_b = await roster.add(ws_b, "student", "en")
            client_r = await roster.add(ws_replay, "student", "en")
            for idx in range(1, 5):
                turn = Turn(f"発話{idx}", 0.0, 1.0, 5, time.monotonic(), 1, "strong_end")
                delivery.confirm(turn)

            # client_r は再接続リプレイ中に言語切替 → _replays が破棄され二重配信されない
            await delivery.replay_history(client_r, 0)
            assert client_r.id in delivery._replays
            delivery.set_language(client_r, "zh")
            assert client_r.id not in delivery._replays

            # A と B が同時に別言語へ切替 → 1件ずつラウンドロビンで進む
            delivery.set_language(client_a, "zh")
            delivery.set_language(client_b, "ko")
            await delivery.drain(timeout=5.0)
        finally:
            await delivery.stop()
            await roster.aclose()

        # client_r に重複配信が無いこと
        r_seqs = [m["seq"] for m in ws_replay.sent if m["type"] == "caption"]
        assert r_seqs == [1, 2, 3, 4]
        assert all(m["lang"] == "zh" for m in ws_replay.sent if m["type"] == "caption")

        # A の全4件が完了する前に B の1件目が届く（ラウンドロビン）
        a_indices = [i for i, (tag, _, _) in enumerate(order) if tag == "A"]
        b_indices = [i for i, (tag, _, _) in enumerate(order) if tag == "B"]
        assert len(a_indices) == 4 and len(b_indices) == 4
        assert b_indices[0] < a_indices[-1]
        assert b_indices[0] < a_indices[1]

    asyncio.run(scenario())


def test_delayed_snapshot_delivers_inflight_caption_to_same_and_new_language_joiners():
    entered = threading.Event()
    release = threading.Event()

    class GatedMT(FakeTranslationEngine):
        def translate(self, text_ja: str, target_lang: str) -> str:
            if text_ja == PHRASE_1000 and target_lang == "en":
                entered.set()
                assert release.wait(5.0)
            return super().translate(text_ja, target_lang)

    config = make_ws_test_config()
    mt = GatedMT(["en", "zh"])
    app = create_app(
        config, Publication(config.server),
        asr_engine=FakeASREngine(), mt_engine=mt,
        join_code=JOIN_CODE, teacher_code=TEACHER_CODE,
    )

    with (
        TestClient(app) as client,
        client.websocket_connect("/ws") as teacher,
        client.websocket_connect("/ws") as early_en,
    ):
        join_teacher(teacher)
        join_student(early_en, "en")
        start_session(teacher)
        send_utterance(teacher, key=1000)

        try:
            assert entered.wait(3.0)
            # seq=1 が翻訳中の境界で、同言語(en)と新言語(zh)の生徒が新規参加
            with (
                client.websocket_connect("/ws") as late_en,
                client.websocket_connect("/ws") as late_zh,
            ):
                join_student(late_en, "en")
                join_student(late_zh, "zh")
                release.set()

                c_early = wait_for(early_en, proto.Caption)
                c_late_en = wait_for(late_en, proto.Caption)
                c_late_zh = wait_for(late_zh, proto.Caption)
                assert (c_early.seq, c_early.text) == (1, f"[en] {PHRASE_1000}")
                assert (c_late_en.seq, c_late_en.text) == (1, f"[en] {PHRASE_1000}")
                assert (c_late_zh.seq, c_late_zh.text) == (1, f"[zh] {PHRASE_1000}")
                # created_at が全生徒で同一のサーバー発話時刻になっている
                assert c_early.created_at is not None
                datetime.fromisoformat(c_early.created_at)
                assert c_late_en.created_at == c_early.created_at
                assert c_late_zh.created_at == c_early.created_at
                # 英語の翻訳は1回だけ（同言語の新規参加で二重推論しない）
                assert mt.calls.count((PHRASE_1000, "en")) == 1
        finally:
            release.set()


def test_speaking_signal_stays_on_while_asr_backlog_has_pending_work():
    signal = SpeakingSignal(True)
    signal.set_accepting_audio(True)
    assert signal.on_vad_activity() is True
    assert signal.on_asr_settled(open=False, has_pending=False, has_backlog=True) is None
    assert signal.current is True
    assert signal.on_asr_settled(open=False, has_pending=False, has_backlog=False) is False
    assert signal.current is False


def test_pipeline_speaking_does_not_flicker_off_while_second_asr_segment_is_queued():
    first_entered = threading.Event()
    release_first = threading.Event()

    class GatedASR(FakeASREngine):
        def __init__(self) -> None:
            super().__init__()
            self._count = 0

        def transcribe(self, pcm16, sample_rate: int) -> ASRResult:
            self._count += 1
            if self._count == 1:
                first_entered.set()
                assert release_first.wait(5.0)
            return super().transcribe(pcm16, sample_rate)

    async def scenario() -> None:
        config = make_ws_test_config()
        roster = Roster(config.limits)
        pipeline = Pipeline(roster, config, GatedASR(), FakeTranslationEngine(["en", "zh"]))
        lesson = Lesson(pipeline, config, join_code=JOIN_CODE, teacher_code=TEACHER_CODE)
        student_ws = RecordingSocket()
        await pipeline.start()
        try:
            await lesson.join(
                student_ws, None,
                proto.JoinMessage(type="join", role="student", code=JOIN_CODE, lang="en"),
                "127.0.0.1",
            )
            await lesson.control("start")
            # 1件目を送って ASR ワーカー上でブロックさせる
            for chunk in utterance_bytes(1000):
                await pipeline.feed_audio(chunk)
            await asyncio.to_thread(first_entered.wait, 3.0)
            # 1件目が処理中の間に2件目の音声をキューへ積む
            for chunk in utterance_bytes(2000):
                await pipeline.feed_audio(chunk)
            assert pipeline.asr_queue_depth >= 1
            release_first.set()
            await pipeline.drain(timeout=5.0)
            await wait_for(student_ws, "caption", seq=2)
            # 送信キューを出し切って全イベントを確認する
            await roster.aclose()
        finally:
            release_first.set()
            await pipeline.stop()
            lesson._recording_executor.shutdown(wait=True)

        speaking_events = [m["on"] for m in student_ws.sent if m["type"] == "speaking"]
        # 1件目と2件目の間で False へ落ちず、[True, False] の1往復で閉じる
        assert speaking_events == [True, False]

    asyncio.run(scenario())


def test_caption_includes_server_created_at_for_live_fallback_and_replay():
    class FailOnceMT(FakeTranslationEngine):
        def __init__(self) -> None:
            super().__init__(["en", "zh"])
            self.failed = False

        def translate(self, text_ja: str, target_lang: str) -> str:
            if not self.failed and target_lang == "en":
                self.failed = True
                raise RuntimeError("mt boom")
            return super().translate(text_ja, target_lang)

    config = make_ws_test_config()
    app = create_app(
        config, Publication(config.server),
        asr_engine=FakeASREngine(), mt_engine=FailOnceMT(),
        join_code=JOIN_CODE, teacher_code=TEACHER_CODE,
    )
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws") as teacher,
        client.websocket_connect("/ws") as student_en,
    ):
        join_teacher(teacher)
        join_student(student_en, "en")
        start_session(teacher)
        send_utterance(teacher, key=1000)
        fallback = wait_for(student_en, proto.Caption)
        assert fallback.untranslated is True
        assert fallback.created_at is not None

        send_utterance(teacher, key=2000)
        live = wait_for(student_en, proto.Caption)
        assert live.untranslated is False
        assert live.created_at is not None

        # 再接続で復元された字幕にも元のサーバー発話時刻が入る
        with client.websocket_connect("/ws") as rejoined:
            join_student(rejoined, "zh", last_seq=0)
            replayed_1 = wait_for(rejoined, proto.Caption, seq=1)
            replayed_2 = wait_for(rejoined, proto.Caption, seq=2)
            assert replayed_1.created_at == fallback.created_at
            assert replayed_2.created_at == live.created_at


async def _noop_overload(_code: proto.ErrorCode, _msg: str) -> None:
    pass


def test_owed_replay_seq_survives_watermark_drop_mid_refresh_translate():
    """Blocker 1 regression: _drop_history_refreshes during await _translate keeps owed seq."""
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        class BlockingFirstRefreshMT(FakeTranslationEngine):
            def __init__(self) -> None:
                super().__init__(["en", "zh"])
                self.held_once = False

            def translate(self, text_ja: str, target_lang: str) -> str:
                return super().translate(text_ja, target_lang)

        class ControlledRunner:
            def __init__(self) -> None:
                self.held = False

            async def run(self, op, *, timeout: float):
                from server.inference import InferenceSucceeded
                if not self.held and op.args[1] == "zh":
                    self.held = True
                    started.set()
                    await release.wait()
                return InferenceSucceeded(value=op(), elapsed_ms=1)

            async def aclose(self) -> None:
                pass

        config = AppConfig(
            mt=MtConfig(engine="fake", cache_size=0),
            limits=LimitsConfig(mt_replay_watermark=1, mt_queue_max=8),
        )
        roster = Roster(config.limits)
        ws = TextCapableSocket()
        client = await roster.add(ws, "student", "en")
        delivery = CaptionDelivery(
            roster, config, BlockingFirstRefreshMT(), _noop_overload,
            runner=ControlledRunner(),  # type: ignore[arg-type]
        )
        delivery.start()
        try:
            u1 = delivery.history.append(t_start=0.0, t_end=1.0, text_ja="一文目", asr_ms=10)
            u2 = delivery.history.append(t_start=1.0, t_end=2.0, text_ja="二文目", asr_ms=10)
            await delivery.replay_history(client, last_seq=0)
            delivery.set_language(client, "zh")

            await asyncio.wait_for(started.wait(), timeout=2)
            u3 = delivery.history.append(t_start=2.0, t_end=3.0, text_ja="三文目", asr_ms=10)
            await delivery.publish(u3, closed_at=0.0)
            release.set()
            await delivery.drain(timeout=5)
            await asyncio.sleep(0.05)

            received = {
                json.loads(raw)["seq"]
                for raw in ws.texts
                if json.loads(raw).get("type") == "caption"
            }
            assert {u1.seq, u2.seq, u3.seq}.issubset(received)
            assert ws.closed_with is None
        finally:
            await delivery.stop()
            await roster.aclose()

    asyncio.run(scenario())


def test_owed_replay_seq_survives_drop_if_full_on_earlier_non_required_caption():
    """Blocker 2 regression: drop_if_full on non-required u1 migrates owed u2 back to _replays."""
    async def scenario() -> None:
        gate = asyncio.Event()

        class GatedTextSocket(TextCapableSocket):
            def __init__(self) -> None:
                super().__init__()
                self.first_sent = asyncio.Event()

            async def send_text(self, text: str) -> None:
                self.first_sent.set()
                await gate.wait()
                await super().send_text(text)

            async def send_json(self, data: object) -> None:
                self.first_sent.set()
                await gate.wait()
                await super().send_json(data)

        config = AppConfig(
            mt=MtConfig(engine="fake", cache_size=0),
            limits=LimitsConfig(send_queue_max=2, send_timeout_s=5.0, mt_replay_watermark=4),
        )
        roster = Roster(config.limits)
        ws = GatedTextSocket()
        client = await roster.add(ws, "student", "en")
        delivery = CaptionDelivery(roster, config, FakeTranslationEngine(["en", "zh"]), _noop_overload)
        delivery.start()
        try:
            u1 = delivery.history.append(t_start=0.0, t_end=1.0, text_ja="一文目", asr_ms=10)
            u2 = delivery.history.append(t_start=1.0, t_end=2.0, text_ja="二文目", asr_ms=10)
            # 送信キューを maxsize - 1 で埋めて、drop_if_full=True の u1 だけ落ちる状態にする
            roster.send(client, {"type": "speaking", "on": True})
            await asyncio.wait_for(ws.first_sent.wait(), timeout=2)
            roster.send(client, {"type": "speaking", "on": False})

            await delivery.replay_history(client, last_seq=u1.seq)
            delivery.set_language(client, "zh")
            await asyncio.sleep(0.05)
            gate.set()
            await delivery.drain(timeout=5)
            await asyncio.sleep(0.05)

            received = [
                json.loads(raw)["seq"]
                for raw in ws.texts
                if json.loads(raw).get("type") == "caption"
            ]
            assert u2.seq in received
            assert ws.closed_with is None
        finally:
            gate.set()
            await delivery.stop()
            await roster.aclose()

    asyncio.run(scenario())


def test_issue_271_student_ui_node_suite():
    node = shutil.which("node")
    assert node is not None
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [node, "--test", "tests/issue_271_student_ui.cjs"],
        cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
