"""Partial results must not escape into the confirmed or recorded path."""

import asyncio
import json
import threading

from server import pipeline as pipeline_module
from server.asr.base import ASRResult
from server.lesson import Lesson
from server.mt.fake_engine import FakeTranslationEngine
from server.pipeline import Pipeline
from server.roster import Roster
from server.turn.assembler import TurnAssembler
from tests.helpers import (
    JOIN_CODE,
    RecordingSocket,
    make_ws_test_config,
    silence_pcm,
    speech_pcm,
    wait_for,
)
from tests.listeners import wait_until
from qa_checks.test_pipeline_contracts import NORMAL, ScriptedASR


async def build(tmp_path, asr):
    config = make_ws_test_config()
    config.recording.out_dir = str(tmp_path)
    config.partial.enabled = True
    roster = Roster(config.limits)
    teacher, student = RecordingSocket(), RecordingSocket()
    await roster.add(teacher, "teacher")
    await roster.add(student, "student", "en")
    mt = FakeTranslationEngine()
    pipeline = Pipeline(roster, config, asr, mt)
    lesson = Lesson(pipeline, config, join_code=JOIN_CODE)
    lesson.set_recording(True)
    await lesson.control("start")
    return pipeline, lesson, teacher, student, mt


async def feed_pause(pipeline):
    await pipeline.feed_audio(speech_pcm(2000, 0.8).tobytes())
    await pipeline.feed_audio(silence_pcm(0.1).tobytes())


def test_mon03_partial_never_enters_recording_or_confirmed_state(tmp_path):
    async def scenario():
        partial = "まだ確定していない説明"
        asr = ScriptedASR([ASRResult(partial), ASRResult(NORMAL)])
        pipeline, lesson, teacher, student, mt = await build(tmp_path, asr)
        await pipeline.start()
        try:
            await wait_until(lambda: pipeline.ready, "pipeline ready")
            await feed_pause(pipeline)
            preview = await wait_for(teacher, "turn.partial", ja=partial)
            await pipeline.drain(timeout=2)
            assert pipeline.captions.history.seq_head == 0
            assert pipeline.captions.history.since(0) == []
            assert mt.calls == []
            assert all(frame["type"] not in {"caption", "turn.partial"} for frame in student.sent)

            await pipeline.feed_audio(silence_pcm(0.5).tobytes())
            final = await wait_for(teacher, "asr_final", seq=1, ja=NORMAL)
            assert final["turn_id"] == preview["turn_id"]
            await wait_for(student, "caption", seq=1, ja=NORMAL)
            directory = await lesson.control("end")
            assert directory is not None
            transcript = (directory / "transcript.jsonl").read_text(encoding="utf-8")
            entries = [json.loads(line) for line in transcript.splitlines()]
            assert [(entry["seq"], entry["ja"]) for entry in entries] == [(1, NORMAL)]
            assert [(turn.seq, turn.text_ja) for turn in pipeline.captions.history.since(0)] == [(1, NORMAL)]
            assert mt.calls == [(NORMAL, "en")]
            assert partial not in transcript
            assert all(frame["type"] != "turn.partial" for frame in student.sent)
        finally:
            await pipeline.stop()

    asyncio.run(scenario())


def test_mon03_busy_final_queue_skips_partial_without_delaying_final(tmp_path):
    async def scenario():
        pipeline, _, teacher, student, _ = await build(tmp_path, ScriptedASR([ASRResult(NORMAL)]))
        try:
            await pipeline.feed_audio(speech_pcm(2000, 0.8).tobytes())
            await pipeline.feed_audio(silence_pcm(0.5).tobytes())
            assert pipeline.asr_queue_depth == 1
            skipped = pipeline.interims_skipped
            await feed_pause(pipeline)
            assert pipeline.interims_skipped == skipped + 1
            assert pipeline.asr_queue_depth == 1

            await pipeline.start()
            await pipeline.drain(timeout=2)
            await wait_for(teacher, "asr_final", seq=1, ja=NORMAL)
            await wait_for(student, "caption", seq=1, ja=NORMAL)
            assert pipeline.asr_partial_calls == 0 and pipeline.asr_calls == 1
            assert pipeline.captions.history.seq_head == 1
        finally:
            await pipeline.stop()

    asyncio.run(scenario())


class GatedASR(ScriptedASR):
    def __init__(self, results):
        super().__init__(results)
        self.entered = threading.Event()
        self.release = threading.Event()

    def transcribe(self, pcm16, sample_rate):
        self.entered.set()
        if not self.release.wait(5):
            raise TimeoutError("QA gate not released")
        return super().transcribe(pcm16, sample_rate)


def test_mon03_stale_turn_is_dropped_and_next_partial_can_run(tmp_path, monkeypatch):
    async def scenario():
        stale, fresh = "すでに過ぎた説明", "続いている説明"
        asr = GatedASR([ASRResult(stale), ASRResult(fresh), ASRResult("")])
        assembler = None

        def capture_assembler(*args, **kwargs):
            nonlocal assembler
            assembler = TurnAssembler(*args, **kwargs)
            return assembler

        monkeypatch.setattr(pipeline_module, "TurnAssembler", capture_assembler)
        pipeline, lesson, teacher, student, mt = await build(tmp_path, asr)
        assert assembler is not None
        await pipeline.start()
        try:
            await wait_until(lambda: pipeline.ready, "pipeline ready")
            await feed_pause(pipeline)
            await wait_until(asr.entered.is_set, "interim ASR starts")
            old_turn = assembler.current_turn_id
            assert old_turn is not None
            await feed_pause(pipeline)
            assert pipeline.interims_skipped == 1

            # The single worker serializes audio events, so inject a rollover at
            # the assembler while the first recognition is explicitly held.
            assert assembler.on_boundary() is None
            new_turn = assembler.reserve_turn_id()
            assert new_turn != old_turn
            asr.release.set()
            await pipeline.drain(timeout=2)
            assert pipeline.partials_stale == 1 and pipeline.partials_sent == 0

            await feed_pause(pipeline)
            preview = await wait_for(teacher, "turn.partial")
            assert (preview["turn_id"], preview["ja"]) == (new_turn, fresh)
            await pipeline.drain(timeout=2)
            assert pipeline.partials_sent == 1
            assert [frame["ja"] for frame in teacher.sent if frame["type"] == "turn.partial"] == [fresh]
            assert pipeline.captions.history.seq_head == 0
            assert pipeline.captions.history.since(0) == []
            assert mt.calls == []
            assert all(frame["type"] not in {"caption", "turn.partial"} for frame in student.sent)
            # The scripted final is filtered, so saving would expose a leaked interim.
            assert await lesson.control("end") is None
            assert not list(tmp_path.rglob("transcript.jsonl"))
        finally:
            asr.release.set()
            await pipeline.stop()

    asyncio.run(scenario())
