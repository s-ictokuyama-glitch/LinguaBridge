"""遅延の内訳（#30）のユニットテスト。

先生ページの stats はこれまで `queue_depth`（ASR待ちとMT待ちの合算件数）と
`median_delay_ms`（総遅延）しか持たず、「どこが詰まっているのか」が読めなかった。
内訳を足すにあたって固定するのは、**先生に誤読させない**ための4点:

    1. `asr_wait_seconds + asr_active_seconds == audio_queue_seconds`
       （合計の意味は変えていない。内訳は合計を割ったもの）
    2. ASR が1件を処理している最中、待ちは 0 になる
       — #25・#29 が二度指摘した「1発話が長いだけ」を「詰まっている」と読む誤りは、
         この2つを分けて初めて機械的に区別できる
    3. 翻訳キャッシュのヒットは `median_mt_ms` の母数に入らない
       — 実測ヒット率 27.8% で母数に混ぜると中央値が 0 へ引っ張られ、
         「翻訳は速い」という逆の結論を先生に見せてしまう
    4. 非live へ遷移したら内訳も総遅延と一緒に消える
       （合計 0ms なのに翻訳 850ms、という読めない表示を作らない）
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import TypeVar

import numpy as np
import pytest

from server.asr.fake_engine import FakeASREngine
from server.asr.base import ASRResult
from server.config import AppConfig, VadConfig
from server.inference import InferenceSucceeded
from server.mt.fake_engine import FakeTranslationEngine
from server.pipeline import Pipeline
from server.roster import Roster
from tests.helpers import RecordingSocket
from tests.helpers import SAMPLE_RATE, silence_pcm, speech_pcm, wait_for

SPEECH_S = 1.0
SILENCE_S = 1.2  # 既定 turn 戦略（morph）の force_silence_ms(1000ms) を超える長さ
MT_WORK_S = 0.05  # 「推論した」と「キャッシュで返した」を中央値で見分けられる長さ
T = TypeVar("T")


class GatedASR(FakeASREngine):
    """transcribe に入ったことを知らせ、解放されるまで戻らないフェイクASR。

    「ASR が処理している最中」の stats を決定的に観測するために使う。
    """

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def transcribe(self, pcm16: np.ndarray, sample_rate: int) -> ASRResult:
        self.entered.set()
        self.release.wait(timeout=5)
        return super().transcribe(pcm16, sample_rate)


class SlowMT(FakeTranslationEngine):
    """1件あたり確実に時間のかかるフェイク翻訳（中央値が 0 に潰れないようにする）。"""

    def translate(self, text_ja: str, target_lang: str) -> str:
        time.sleep(MT_WORK_S)
        return super().translate(text_ja, target_lang)


async def make_pipeline(
    asr: FakeASREngine | None = None,
    mt: FakeTranslationEngine | None = None,
    *,
    students: int = 0,
) -> Pipeline:
    config = AppConfig(vad=VadConfig(engine="energy", threshold=300))
    roster = Roster()
    langs = [lang.code for lang in config.languages]
    for i in range(students):
        await roster.add(RecordingSocket(), "student", langs[0])
    pipeline = Pipeline(roster, config, asr or FakeASREngine(), mt or FakeTranslationEngine(langs))
    await pipeline.set_accepting_audio(True)
    return pipeline


def utterance_bytes(key: int = 2000) -> bytes:
    return np.concatenate([speech_pcm(key, SPEECH_S), silence_pcm(SILENCE_S)]).tobytes()


# ---- 1・2: 待ちと処理中を分ける ----


def test_breakdown_sums_to_audio_queue_seconds() -> None:
    """内訳は合計を割ったもの。`audio_queue_seconds` の意味は変わっていない。"""

    async def scenario() -> None:
        pipeline = await make_pipeline()
        assert pipeline.asr_wait_seconds == 0.0
        assert pipeline.asr_active_seconds == 0.0

        await pipeline.feed_audio(utterance_bytes())
        # ワーカー未起動＝まだ誰も取り出していないので、全量が「待ち」
        assert pipeline.asr_active_seconds == 0.0
        assert pipeline.asr_wait_seconds == pytest.approx(
            pipeline.audio_queue_seconds, abs=1e-6
        )

    asyncio.run(scenario())


def test_in_flight_segment_is_not_counted_as_waiting() -> None:
    """処理中の1発話は「待ち 0秒」になる。

    #25・#29 が指摘した誤読そのもの: 合算値だけを見せると、長い発話を1件
    処理しているだけの健全な状態が「詰まっている」に見える。
    """

    asr = GatedASR()

    async def scenario() -> None:
        pipeline = await make_pipeline(asr)
        await pipeline.feed_audio(utterance_bytes())
        await pipeline.start()
        try:
            async with asyncio.timeout(5):
                while not asr.entered.is_set():
                    await asyncio.sleep(0.01)
            stats = pipeline.stats_snapshot()
            assert stats.asr_active_seconds > 0
            assert stats.asr_wait_seconds == 0.0
            # 合計は従来どおり（滞留の指標としての意味を変えていない）
            assert stats.audio_queue_seconds == stats.asr_active_seconds
        finally:
            asr.release.set()
            await pipeline.stop()

    asyncio.run(scenario())


def test_waiting_and_active_are_reported_separately() -> None:
    """後ろで待っている発話があるときだけ「待ち」が立つ。"""

    asr = GatedASR()

    async def scenario() -> None:
        pipeline = await make_pipeline(asr)
        await pipeline.feed_audio(utterance_bytes(2000))
        await pipeline.feed_audio(utterance_bytes(1000))
        await pipeline.start()
        try:
            async with asyncio.timeout(5):
                while not asr.entered.is_set():
                    await asyncio.sleep(0.01)
            stats = pipeline.stats_snapshot()
            assert stats.asr_active_seconds > 0
            assert stats.asr_wait_seconds > 0
            assert stats.asr_wait_seconds + stats.asr_active_seconds == pytest.approx(
                stats.audio_queue_seconds, abs=0.02
            )
        finally:
            asr.release.set()
            await pipeline.stop()

    asyncio.run(scenario())


def test_active_returns_to_zero_after_drain() -> None:
    """処理を終えれば「処理中」も 0 に戻る（失敗しても積み上がらない）。"""

    async def scenario() -> None:
        pipeline = await make_pipeline()
        await pipeline.feed_audio(utterance_bytes())
        await pipeline.start()
        try:
            async with asyncio.timeout(5):
                while pipeline.audio_queue_seconds > 0:
                    await asyncio.sleep(0.01)
            assert pipeline.asr_active_seconds == 0.0
            assert pipeline.asr_wait_seconds == 0.0
        finally:
            await pipeline.stop()

    asyncio.run(scenario())


# ---- 3: 段ごとの中央値 ----


async def _run_utterances(pipeline: Pipeline, *keys: int) -> None:
    for key in keys:
        await pipeline.feed_audio(utterance_bytes(key))
    async with asyncio.timeout(10):
        while pipeline.audio_queue_seconds > 0 or pipeline.stats_snapshot().mt_queue_depth:
            await asyncio.sleep(0.01)
        await pipeline.drain()


def test_medians_are_populated_after_processing() -> None:
    async def scenario() -> None:
        pipeline = await make_pipeline(mt=SlowMT(["en", "zh"]), students=1)
        assert pipeline.stats_snapshot().median_asr_ms == 0  # 材料が無ければ 0
        assert pipeline.stats_snapshot().median_mt_ms == 0
        await pipeline.start()
        try:
            await _run_utterances(pipeline, 2000)
            stats = pipeline.stats_snapshot()
            assert stats.median_asr_ms >= 0  # フェイクASRは一瞬なので値は問わない
            assert stats.median_mt_ms >= MT_WORK_S * 1000 * 0.8
        finally:
            await pipeline.stop()

    asyncio.run(scenario())


class TimedRunner:
    def __init__(self, elapsed_ms: Callable[[], int]) -> None:
        self.elapsed_ms = elapsed_ms

    async def run(self, operation: Callable[[], T], *, timeout: float | None) -> InferenceSucceeded[T]:
        return InferenceSucceeded(operation(), self.elapsed_ms())

    async def aclose(self) -> None:
        pass


def test_stats_latency_window_and_replay_accounting(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        elapsed_ms = 0
        monkeypatch.setattr("server.audio.vad.time", SimpleNamespace(monotonic=lambda: 0.0))
        monkeypatch.setattr("server.caption_delivery.time", SimpleNamespace(
            monotonic=lambda: (elapsed_ms + 40.25) / 1000,
        ))
        asr = FakeASREngine()
        asr.PHRASES = {1000 + i: f"授業の項目{i}。" for i in range(1, 22)}
        config = AppConfig(vad=VadConfig(engine="energy", threshold=300))
        roster = Roster()
        await roster.add(RecordingSocket(), "student", "en")
        pipeline = Pipeline(
            roster, config, asr, FakeTranslationEngine(config.language_codes),
            asr_runner=TimedRunner(lambda: elapsed_ms), mt_runner=TimedRunner(lambda: elapsed_ms + 20),
        )

        def medians() -> tuple[int, int, int]:
            stats = pipeline.stats_snapshot()
            return stats.median_asr_ms, stats.median_mt_ms, stats.median_delay_ms

        assert medians() == (0, 0, 0)
        await pipeline.set_accepting_audio(True)
        await pipeline.start()
        try:
            for number in range(1, 21):
                elapsed_ms = 3 * number
                await pipeline.feed_audio(utterance_bytes(1000 + number))
                await pipeline.drain()
            assert medians() == (31, 51, 71)

            elapsed_ms = 63
            await pipeline.feed_audio(utterance_bytes(1021))
            await pipeline.drain()
            assert medians() == (34, 54, 74)

            elapsed_ms = 120
            await pipeline.feed_audio(utterance_bytes(1021))
            await pipeline.drain()
            assert medians() == (37, 54, 77)
            assert (pipeline.stats_snapshot().mt_calls, pipeline.stats_snapshot().mt_cache_hits) == (21, 1)

            socket = RecordingSocket()
            student = await roster.add(socket, "student", "zh")
            await pipeline.captions.replay_history(student, last_seq=20)
            await pipeline.drain()
            assert medians() == (37, 57, 77)
            assert (pipeline.stats_snapshot().mt_calls, pipeline.stats_snapshot().mt_cache_hits) == (22, 2)
            async with asyncio.timeout(2):
                replayed = [await wait_for(socket, "caption") for _ in range(2)]
            assert [(frame["seq"], frame["delay_ms"]) for frame in replayed] == [(21, 0), (22, 0)]

            await pipeline.set_accepting_audio(False)
            assert medians() == (0, 0, 0)
            assert (pipeline.stats_snapshot().asr_calls, pipeline.stats_snapshot().mt_calls) == (22, 22)
        finally:
            await pipeline.stop()

    asyncio.run(scenario())


def test_cache_hits_do_not_dilute_median_mt_ms() -> None:
    """キャッシュヒットは「推論していない」ので中央値の母数に入れない。

    入れると、同じ文が繰り返される授業ほど中央値が 0 に近づき、
    「翻訳は速い」という逆の結論を先生に見せてしまう。
    節約できたぶんは `mt_cache_hit_rate` が別に表している。
    """

    async def scenario() -> None:
        mt = SlowMT(["en", "zh"])
        pipeline = await make_pipeline(mt=mt, students=1)
        await pipeline.start()
        try:
            # 同じ発話を2回。2回目は必ずキャッシュで返る
            await _run_utterances(pipeline, 2000)
            after_first = pipeline.stats_snapshot().median_mt_ms
            await _run_utterances(pipeline, 2000)
            stats = pipeline.stats_snapshot()

            assert stats.mt_cache_hits > 0, "2回目はキャッシュで返っているはず"
            assert len(mt.calls) == 1, "推論は1回だけ"
            # ヒットを 0ms として数えていれば中央値は半分以下に落ちる
            assert stats.median_mt_ms == after_first
            assert stats.median_mt_ms >= MT_WORK_S * 1000 * 0.8
        finally:
            await pipeline.stop()

    asyncio.run(scenario())


def test_mt_queue_depth_is_a_part_of_queue_depth() -> None:
    """翻訳待ちの件数は合算値の一部。合算値の意味は変えていない。"""

    async def scenario() -> None:
        pipeline = await make_pipeline()
        stats = pipeline.stats_snapshot()
        assert stats.mt_queue_depth == 0
        await pipeline.feed_audio(utterance_bytes())
        stats = pipeline.stats_snapshot()
        assert stats.mt_queue_depth <= stats.queue_depth

    asyncio.run(scenario())


# ---- 4: 非live でのリセット ----


def test_breakdown_medians_reset_when_not_live() -> None:
    """一時停止・終了で内訳も消す。総遅延だけ 0 で内訳が残ると読めない表示になる。"""

    async def scenario() -> None:
        pipeline = await make_pipeline(mt=SlowMT(["en", "zh"]), students=1)
        await pipeline.start()
        try:
            await _run_utterances(pipeline, 2000)
            assert pipeline.stats_snapshot().median_mt_ms > 0

            await pipeline.set_accepting_audio(False)
            await pipeline.flush_audio()
            stats = pipeline.stats_snapshot()
            assert stats.median_delay_ms == 0
            assert stats.median_asr_ms == 0
            assert stats.median_mt_ms == 0
        finally:
            await pipeline.stop()

    asyncio.run(scenario())


def test_seconds_are_seconds_not_samples() -> None:
    """内訳も秒（サンプル数ではない）。合計と同じ単位であること。"""

    async def scenario() -> None:
        pipeline = await make_pipeline()
        await pipeline.feed_audio(utterance_bytes())
        assert pipeline.asr_wait_seconds < (SPEECH_S + SILENCE_S) * SAMPLE_RATE / 100

    asyncio.run(scenario())
