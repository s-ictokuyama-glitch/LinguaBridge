"""拡張遅延計測（言語別 median/p95/max + VAD 確定前待ち、#270）のユニットテスト。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from server.asr.base import ASRResult
from server.asr.fake_engine import FakeASREngine
from server.asr_backlog import FlushTurn
from server.audio.vad import EnergyVAD, Segment, VoiceSegmenter
from server.config import AppConfig, MtConfig, VadConfig
from server.latency import LatencySamples
from server.mt.fake_engine import FakeTranslationEngine
from server.pipeline import Pipeline
from server.roster import Roster
from tests.helpers import RecordingSocket, silence_pcm, speech_pcm


class SequenceASR(FakeASREngine):
    def __init__(self, texts: list[str]) -> None:
        super().__init__()
        self._texts = list(texts)
        self._idx = 0

    def transcribe(self, pcm16: np.ndarray, sample_rate: int) -> ASRResult:
        text = self._texts[self._idx % len(self._texts)]
        self._idx += 1
        return ASRResult(text=text)


def test_latency_samples_percentiles_and_summary() -> None:
    samples = LatencySamples()
    assert samples.summary() == {"median_ms": 0, "p95_ms": 0, "max_ms": 0}

    for v in range(100, 2100, 100):  # 20 samples: 100..2000
        samples.append(v)

    assert samples.median_ms() == 1050
    assert samples.p95_ms() == 1900
    assert samples.max_ms() == 2000
    assert samples.summary() == {"median_ms": 1050, "p95_ms": 1900, "max_ms": 2000}

    samples.clear()
    assert samples.summary() == {"median_ms": 0, "p95_ms": 0, "max_ms": 0}


def test_voice_segmenter_records_exact_vad_wait_ms(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.audio.vad.time", SimpleNamespace(monotonic=lambda: 10.0))
    segmenter = VoiceSegmenter(EnergyVAD(300.0), min_silence_ms=500, frame_ms=100)
    pcm = np.concatenate([speech_pcm(2000, 0.5), silence_pcm(0.6)])
    events = segmenter.feed(pcm)
    segments = [e for e in events if isinstance(e, Segment)]
    assert len(segments) == 1
    assert segments[0].vad_wait_ms == 500


def test_pipeline_stats_reports_per_lang_p95_max_and_vad_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        clock = [0.0]
        monkeypatch.setattr("server.audio.vad.time", SimpleNamespace(monotonic=lambda: 0.0))
        monkeypatch.setattr("server.caption_delivery.time", SimpleNamespace(monotonic=lambda: clock[0]))

        class SteppedMT(FakeTranslationEngine):
            def translate(self, text_ja: str, target_lang: str) -> str:
                # 言語ごとに異なる遅延を作る（en: +0.2s, zh: +0.5s）
                clock[0] += 0.2 if target_lang == "en" else 0.5
                return super().translate(text_ja, target_lang)

        config = AppConfig(
            vad=VadConfig(engine="energy", threshold=300),
            mt=MtConfig(engine="fake", cache_size=0),
        )
        roster = Roster()
        await roster.add(RecordingSocket(), "student", "en")
        await roster.add(RecordingSocket(), "student", "zh")
        # 1件目: 句点で即確定 (vad_wait=500ms) / 2件目: 継続文で force_silence_ms 待ち (vad_wait=1000ms)
        asr = SequenceASR(["光合成です。", "それから"])
        pipeline = Pipeline(roster, config, asr, SteppedMT(["en", "zh"]))

        await pipeline.set_accepting_audio(True)
        await pipeline.start()
        try:
            for _ in range(2):
                clock[0] = 0.0
                pcm = np.concatenate([speech_pcm(2000, 0.5), silence_pcm(1.2)]).tobytes()
                await pipeline.feed_audio(pcm)
                await pipeline.drain(timeout=5)

            stats = pipeline.stats_snapshot()
            # 1発話あたり en=200ms, zh=700ms（en の後に直列で +500ms）
            assert stats.delay_by_lang == {
                "en": {"median_ms": 200, "p95_ms": 200, "max_ms": 200},
                "zh": {"median_ms": 700, "p95_ms": 700, "max_ms": 700},
            }
            assert stats.median_delay_ms == 450
            assert stats.p95_delay_ms == 700
            assert stats.max_delay_ms == 700
            # 1件目 vad_wait=500ms (x2 langs), 2件目 TurnBoundary vad_wait=1000ms (x2 langs) -> median 750ms
            assert stats.median_vad_wait_ms == 750
            # e2e = [700, 1200, 1200, 1700] -> median 1200, p95 1700, max 1700
            assert stats.median_e2e_delay_ms == 1200
            assert stats.p95_e2e_delay_ms == 1700
            assert stats.max_e2e_delay_ms == 1700

            await pipeline.set_accepting_audio(False)
            cleared = pipeline.stats_snapshot()
            assert cleared.p95_delay_ms == 0
            assert cleared.max_delay_ms == 0
            assert cleared.median_vad_wait_ms == 0
            assert cleared.median_e2e_delay_ms == 0
            assert cleared.delay_by_lang == {}
        finally:
            await pipeline.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("completion", ["asr_failure", "flush", "early_sentence"])
def test_e2e_uses_the_end_of_the_published_speech(monkeypatch, completion):
    monkeypatch.setattr("server.caption_delivery.time", SimpleNamespace(monotonic=lambda: 16.0))
    prefix = "光合成は葉緑体で行われます。"
    full = prefix + "次の図を見て"

    class ASR(FakeASREngine):
        def transcribe(self, pcm16, sample_rate):
            if pcm16[0] == 2:
                raise RuntimeError("後続の音声認識に失敗")
            return ASRResult(text=full if completion == "early_sentence" else "この式で")

    def segment(start, end, value):
        return Segment(
            pcm=np.full(round((end - start) * 16000), value, dtype=np.int16),
            t_start=start, t_end=end, closed_at=end + 0.5, vad_wait_ms=500,
        )

    async def scenario():
        config = AppConfig(
            vad=VadConfig(engine="energy", threshold=300),
            mt=MtConfig(engine="fake", cache_size=0),
        )
        roster = Roster()
        socket = RecordingSocket()
        await roster.add(socket, "student", "en")
        pipeline = Pipeline(roster, config, ASR(), FakeTranslationEngine(["en"]))
        await pipeline.start()
        try:
            if completion == "early_sentence":
                await pipeline._process_segment(segment(0, 13, 1))
                end = 13 * len(prefix) / len(full)
            else:
                await pipeline._process_segment(segment(0, 1, 1))
                if completion == "asr_failure":
                    await pipeline._process_segment(segment(1.5, 15.5, 2))
                else:
                    await pipeline._close_pending_turn(FlushTurn(closed_at=16.0))
                end = 1
            await pipeline.drain(timeout=3)
            stats = pipeline.stats_snapshot()
        finally:
            await pipeline.stop()
        expected = prefix if completion == "early_sentence" else "この式で"
        assert [m["ja"] for m in socket.sent if m["type"] == "caption"] == [expected]
        assert stats.max_e2e_delay_ms == round((16 - end) * 1000)

    asyncio.run(scenario())
