"""#276: 遅い生徒の受信遅延注入に対する配信隔離・eviction・再接続復元耐久試験。"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from server.asr.base import ASRResult
from server.config import AppConfig, LimitsConfig, VadConfig
from server.connection import Connection
from server.lesson import Lesson
from server.pipeline import Pipeline
from server.roster import Roster
from server.ws_protocol import JoinMessage


class _RecordingSocket:
    def __init__(self, *, send_delay_s: float = 0.0) -> None:
        self.send_delay_s = send_delay_s
        self.frames: list[dict] = []
        self.closed_codes: list[int] = []
        self.closed = False

    async def send_text(self, payload: str) -> None:
        if self.send_delay_s > 0:
            await asyncio.sleep(self.send_delay_s)
        if self.closed:
            raise ConnectionResetError("closed")
        self.frames.append(json.loads(payload))

    async def send_json(self, payload: dict) -> None:
        if self.send_delay_s > 0:
            await asyncio.sleep(self.send_delay_s)
        if self.closed:
            raise ConnectionResetError("closed")
        self.frames.append(dict(payload))

    async def close(self, code: int = 1000) -> None:
        self.closed = True
        self.closed_codes.append(code)


class _SequentialAsr:
    def __init__(self) -> None:
        self._n = 0

    def warmup(self) -> None:
        pass

    def transcribe(self, pcm, sample_rate: int = 16000) -> ASRResult:
        self._n += 1
        return ASRResult(text=f"授業の解説その{self._n}です。")


class _FastMt:
    model_version = "fake-endurance-v1"

    def warmup(self) -> None:
        pass

    def translate(self, text_ja: str, target_lang: str, context: tuple[str, ...] = ()) -> str:
        return f"[{target_lang}] {text_ja}"


def test_slow_student_latency_injection_does_not_block_healthy_students_and_recovers():
    asyncio.run(_run_slow_student_endurance())


async def _run_slow_student_endurance():
    total_utterances = 40
    config = AppConfig(
        vad=VadConfig(engine="energy", threshold=300, min_silence_ms=200),
        limits=LimitsConfig(
            send_queue_max=6,
            send_timeout_s=0.15,
            mt_queue_max=128,
            mt_replay_watermark=64,
        ),
        history_resend=50,
    )
    config.turn.strategy = "simple"

    roster = Roster(config.limits)
    pipeline = Pipeline(roster, config, _SequentialAsr(), _FastMt())
    lesson = Lesson(pipeline, config, join_code="4821")

    teacher_ws = _RecordingSocket()
    healthy_en_ws = _RecordingSocket()
    healthy_zh_ws = _RecordingSocket()
    # 受信遅延を send_timeout_s より十分長く注入して送信タイムアウト / キュー溢れを起こす
    slow_en_ws = _RecordingSocket(send_delay_s=0.5)

    teacher_conn = Connection(teacher_ws, "127.0.0.1", lesson, config.limits)
    await pipeline.start()
    assert pipeline._warmup_task is not None
    await asyncio.wait_for(pipeline._warmup_task, timeout=5.0)
    assert pipeline.ready

    try:
        await teacher_conn.receive(
            json.dumps({"type": "join", "role": "teacher", "code": lesson.teacher_code})
        )
        await teacher_conn.receive(json.dumps({"type": "control", "action": "start"}))

        healthy_en = await lesson.join(
            healthy_en_ws,
            None,
            JoinMessage(type="join", role="student", code="4821", lang="en"),
            "127.0.0.2",
        )
        healthy_zh = await lesson.join(
            healthy_zh_ws,
            None,
            JoinMessage(type="join", role="student", code="4821", lang="zh"),
            "127.0.0.3",
        )
        slow_en = await lesson.join(
            slow_en_ws,
            None,
            JoinMessage(type="join", role="student", code="4821", lang="en"),
            "127.0.0.4",
        )
        assert healthy_en is not None and healthy_zh is not None and slow_en is not None

        speech_chunk = (2000).to_bytes(2, "little", signed=True) * 1600  # 100ms
        silence_chunk = bytes(3200)  # 100ms

        t0 = time.monotonic()
        for _ in range(total_utterances):
            await teacher_conn.receive(speech_chunk)
            await teacher_conn.receive(speech_chunk)
            for _ in range(3):
                await teacher_conn.receive(silence_chunk)
        await pipeline.drain(timeout=10.0)
        elapsed_s = time.monotonic() - t0

        # 遅い生徒(0.5s/件 x 40件 = 20s)に引きずられず健全生徒と教師が短時間で完了すること
        assert elapsed_s < 5.0, f"healthy delivery stalled by slow student: {elapsed_s:.2f}s"

        # 健全な生徒の送信キューを吐き切る
        for client in (healthy_en, healthy_zh):
            sender = roster._senders.get(client.id)
            if sender is not None:
                await asyncio.wait_for(sender._queue.join(), timeout=5.0)

        healthy_en_seqs = [f["seq"] for f in healthy_en_ws.frames if f["type"] == "caption"]
        healthy_zh_seqs = [f["seq"] for f in healthy_zh_ws.frames if f["type"] == "caption"]
        teacher_final_seqs = [f["seq"] for f in teacher_ws.frames if f["type"] == "asr_final"]
        expected_seqs = list(range(1, total_utterances + 1))

        assert healthy_en_seqs == expected_seqs
        assert healthy_zh_seqs == expected_seqs
        assert teacher_final_seqs == expected_seqs
        assert not healthy_en_ws.closed
        assert not healthy_zh_ws.closed

        # 遅い生徒は過負荷またはタイムアウトで隔離切断される（実 WS 受信ループが終了し leave が走る）
        deadline = time.monotonic() + 3.0
        while not slow_en_ws.closed and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert slow_en_ws.closed, "slow student socket must be closed on backpressure/timeout"
        assert any(code in (1008, 1013) for code in slow_en_ws.closed_codes)
        await lesson.leave(slow_en)
        assert not roster.contains(slow_en)

        # 遅い生徒が通信回復後に last_seq 付きで再参加し、欠落分を重複なく全件復元できること
        received_before = [f["seq"] for f in slow_en_ws.frames if f["type"] == "caption"]
        last_seq = max(received_before) if received_before else 0
        recovered_ws = _RecordingSocket(send_delay_s=0.0)
        recovered = await lesson.join(
            recovered_ws,
            None,
            JoinMessage(type="join", role="student", code="4821", lang="en", last_seq=last_seq),
            "127.0.0.4",
        )
        assert recovered is not None
        await pipeline.drain(timeout=5.0)
        sender = roster._senders.get(recovered.id)
        assert sender is not None
        await asyncio.wait_for(sender._queue.join(), timeout=5.0)

        replayed_seqs = [f["seq"] for f in recovered_ws.frames if f["type"] == "caption"]
        assert replayed_seqs == list(range(last_seq + 1, total_utterances + 1))
        assert received_before + replayed_seqs == expected_seqs
        # 番号が合っていても未訳の原文や別言語への配信を成功扱いにしない。
        for lang, frames in (
            ("en", healthy_en_ws.frames),
            ("zh", healthy_zh_ws.frames),
            ("en", slow_en_ws.frames + recovered_ws.frames),
        ):
            captions = [f for f in frames if f["type"] == "caption"]
            for seq, caption in zip(expected_seqs, captions, strict=True):
                original = f"授業の解説その{seq}です。"
                assert caption["ja"] == original
                assert caption["lang"] == lang
                assert not caption["untranslated"]
                assert caption["text"] == f"[{lang}] {original}"
    finally:
        await pipeline.stop()
        assert len(roster._senders) == 0
