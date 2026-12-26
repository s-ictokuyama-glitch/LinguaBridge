"""キューの境界とバックプレッシャ（#25 A-1 / A-2 / A-5）。

「壊れ方」を固定する。過負荷でも
- 先生WSの受信ループは止まらない（＝授業中に操作不能にならない）
- 確定発話は捨てない。捨てるのはASR前の音声と再接続復元ジョブだけ
- 捨てたときは黙っていない（先生へ通知が出る）

推論ワーカーは動かさず（`pipeline.start()` を呼ばない）、キューへの積み方だけを見る。
"""

from __future__ import annotations

import asyncio
import threading
import time

import numpy as np
import pytest

from server.asr.base import ASRResult
from server.asr.fake_engine import FakeASREngine
from server.asr_backlog import AsrBacklog
from server.audio.vad import Segment
from server.mt.fake_engine import FakeTranslationEngine
from server.pipeline import Pipeline
from server.roster import Roster
from tests.helpers import JOIN_CODE, RecordingSocket, make_ws_test_config, silence_pcm, speech_pcm

SAMPLE_RATE = 16000


class CollectingSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed_with: int | None = None

    async def send_json(self, data: object) -> None:
        self.sent.append(dict(data))  # type: ignore[arg-type]

    async def close(self, code: int = 1000) -> None:
        self.closed_with = code


async def make_pipeline(**limit_overrides) -> tuple[Pipeline, Roster]:
    config = make_ws_test_config()
    for key, value in limit_overrides.items():
        setattr(config.limits, key, value)
    roster = Roster(config.limits)
    pipeline = Pipeline(roster, config, FakeASREngine(), FakeTranslationEngine(["en"]))
    await pipeline.set_accepting_audio(True)
    return pipeline, roster


def segment_of(seconds: float) -> Segment:
    samples = np.full(int(SAMPLE_RATE * seconds), 1000, dtype=np.int16)
    return Segment(pcm=samples, t_start=0.0, t_end=seconds, closed_at=time.monotonic())


async def attach_teacher(roster: Roster) -> CollectingSocket:
    ws = CollectingSocket()
    await roster.add(ws, "teacher")
    return ws


async def settle() -> None:
    """送信タスクが1件処理するのを待つ（配信は非同期）。"""
    for _ in range(20):
        await asyncio.sleep(0.01)


class TestAudioIngestBound:
    def test_audio_is_bounded_by_seconds_not_by_count(self):
        """件数ではなく秒数で切る。1発話は 0.3〜30秒と幅があり、
        件数では「実時間でどれだけ遅れているか」を表現できない。"""

        async def scenario() -> None:
            backlog = AsrBacklog(5.0)
            for _ in range(20):
                backlog.offer(segment_of(0.5))
            assert backlog.total_seconds <= 5.0
            # 秒数で切っているなら 0.5秒×10件 は入る。件数の上限ではない
            assert backlog.total_seconds == pytest.approx(5.0, abs=0.5)

        asyncio.run(scenario())

    def test_an_empty_queue_always_accepts_even_an_oversized_segment(self):
        """上限より長い1発話でも、待ち行列が空なら必ず受ける。
        でないと max_utterance_s による強制分割が丸ごと消える。"""

        async def scenario() -> None:
            backlog = AsrBacklog(5.0)
            backlog.offer(segment_of(30.0))
            assert backlog.total_seconds == pytest.approx(30.0, abs=0.1)

        asyncio.run(scenario())

    def test_dropping_audio_is_reported_to_the_teacher(self):
        """黙って捨てない（Parapper R-6）。先生の画面に理由が出る。"""

        async def scenario() -> None:
            pipeline, roster = await make_pipeline(asr_queue_seconds=2.0)
            ws = await attach_teacher(roster)
            for _ in range(10):
                await pipeline.feed_audio(
                    np.concatenate([speech_pcm(2000, 1.0), silence_pcm(1.2)]).tobytes()
                )
            await settle()
            codes = [m.get("code") for m in ws.sent]
            assert "audio_dropped" in codes, "音声を捨てたのに先生へ通知していない"
            assert codes.count("audio_dropped") == 1, "クールダウンが効かず通知を連発している"
            await pipeline.stop()

        asyncio.run(scenario())

    def test_feed_audio_does_not_block_when_the_backlog_is_full(self):
        """`feed_audio` は先生WSの受信ループの中にある。ここで待つと
        control(pause/end) まで読めなくなる。"""

        async def scenario() -> None:
            pipeline, _ = await make_pipeline(asr_queue_seconds=1.0)
            for _ in range(50):
                await asyncio.wait_for(
                    pipeline.feed_audio(
                        np.concatenate([speech_pcm(2000, 1.0), silence_pcm(1.2)]).tobytes()
                    ),
                    timeout=0.5,
                )

        asyncio.run(scenario())


class TestOverloadSignal:
    def test_overload_is_judged_on_seconds_for_the_asr_side(self):
        """ASR側の過負荷は件数でなく秒数で判定する（#25 A-5）。"""

        async def scenario() -> None:
            pipeline, _ = await make_pipeline(asr_queue_seconds=60.0)
            assert pipeline.stats_snapshot().overloaded is False
            # 1件しか積んでいなくても、長さが閾値を超えていれば過負荷
            await pipeline.feed_audio(
                np.concatenate([speech_pcm(2000, 10.0), silence_pcm(0.5)]).tobytes()
            )
            stats = pipeline.stats_snapshot()
            assert stats.queue_depth == 1
            assert 10.0 <= stats.audio_queue_seconds <= 10.5
            assert stats.overloaded is True, "件数が少ないだけで過負荷を見逃している"

        asyncio.run(scenario())

    def test_short_backlog_of_many_segments_is_not_overload(self):
        """逆に、細切れが数件並んでいるだけなら過負荷ではない。"""

        async def scenario() -> None:
            pipeline, _ = await make_pipeline(asr_queue_seconds=60.0)
            for _ in range(4):
                await pipeline.feed_audio(
                    np.concatenate([speech_pcm(2000, 0.3), silence_pcm(0.5)]).tobytes()
                )
            stats = pipeline.stats_snapshot()
            assert stats.queue_depth == 4
            assert stats.overloaded is False

        asyncio.run(scenario())

    def test_single_long_active_utterance_does_not_trigger_overload(self):
        """処理中の1発話が長いだけで待ち秒数が0なら過負荷にしない（#265）。"""

        class GatedASR(FakeASREngine):
            def __init__(self) -> None:
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def transcribe(self, pcm16: np.ndarray, sample_rate: int) -> ASRResult:
                self.entered.set()
                self.release.wait(timeout=5)
                return super().transcribe(pcm16, sample_rate)

        async def scenario() -> None:
            config = make_ws_test_config()
            config.limits.asr_queue_seconds = 60.0
            config.monitoring.overload_audio_seconds = 10.0
            asr = GatedASR()
            pipeline = Pipeline(Roster(config.limits), config, asr, FakeTranslationEngine(["en"]))
            await pipeline.set_accepting_audio(True)
            await pipeline.feed_audio(
                np.concatenate([speech_pcm(2000, 15.0), silence_pcm(0.5)]).tobytes()
            )
            await pipeline.start()
            try:
                async with asyncio.timeout(5):
                    while not asr.entered.is_set():
                        await asyncio.sleep(0.01)
                stats = pipeline.stats_snapshot()
                assert stats.asr_active_seconds >= 15.0
                assert stats.asr_wait_seconds == 0.0
                assert stats.overloaded is False

                # 待機側に閾値以上の音声が積まれたら過負荷になる
                await pipeline.feed_audio(
                    np.concatenate([speech_pcm(1000, 10.5), silence_pcm(0.5)]).tobytes()
                )
                queued_stats = pipeline.stats_snapshot()
                assert queued_stats.asr_wait_seconds >= 10.0
                assert queued_stats.overloaded is True
            finally:
                asr.release.set()
                await pipeline.stop()

        asyncio.run(scenario())


def test_live_translation_in_progress_is_not_an_empty_pipeline():
    async def scenario():
        class GatedMT(FakeTranslationEngine):
            def translate(self, text, lang):
                entered.set()
                return super().translate(text, lang)

        entered, release = threading.Event(), threading.Event()
        config = make_ws_test_config()
        roster = Roster(config.limits)
        pipeline = Pipeline(roster, config, FakeASREngine(), GatedMT(["en"], gate=release))
        await roster.add(CollectingSocket(), "student", "en")
        await pipeline.start()
        try:
            await pipeline.set_accepting_audio(True)
            await pipeline.feed_audio(np.concatenate([speech_pcm(1000, 0.5), silence_pcm(1.0)]).tobytes())
            await pipeline.flush_audio()
            assert await asyncio.to_thread(entered.wait, 4)
            stats = pipeline.stats_snapshot()
            assert stats.mt_queue_depth == 0
            assert stats.model_dump().get("live_pending") is True
            release.set()
            await pipeline.drain_live(timeout=4)
            assert pipeline.stats_snapshot().model_dump()["live_pending"] is False
        finally:
            release.set()
            await pipeline.stop()

    asyncio.run(scenario())


def test_teacher_downlink_congestion_drops_stats_and_partial_without_disconnecting():
    """先生の送信キューが詰まっても stats / partial を間引き、先生接続を切らない（#266）。"""
    from server import ws_protocol as proto

    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        class GatedTeacherSocket(CollectingSocket):
            async def send_json(self, data: object) -> None:
                entered.set()
                await release.wait()
                await super().send_json(data)

        pipeline, roster = await make_pipeline(send_queue_max=2, send_timeout_s=5.0)
        ws = GatedTeacherSocket()
        await roster.add(ws, "teacher")
        try:
            await pipeline.send_to_teacher(pipeline.stats_snapshot())
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            for rev in range(1, 5):
                await pipeline.send_to_teacher(
                    proto.TurnPartial(turn_id=1, revision=rev, ja=f"途中{rev}")
                )
                await pipeline.send_to_teacher(pipeline.stats_snapshot())
            assert ws.closed_with is None
            assert roster.teacher() is not None
            await pipeline.send_to_teacher(proto.AsrFinal(seq=1, ja="確定文", asr_ms=10))
            release.set()
            await settle()
            assert ws.closed_with is None
            assert any(m.get("type") == "asr_final" and m.get("seq") == 1 for m in ws.sent)
        finally:
            release.set()
            await pipeline.stop()

    asyncio.run(scenario())
