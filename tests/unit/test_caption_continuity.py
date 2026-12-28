"""言語の変更と再参加がライブ配信に重なる場合の字幕の完全性。"""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from functools import partial

import pytest

from server.asr.fake_engine import FakeASREngine
from server.inference import InferenceSucceeded, InferenceTimedOut
from server.lesson import Lesson
from server.mt.fake_engine import FakeTranslationEngine
from server.pipeline import Pipeline
from server.roster import Roster
from server.ws_protocol import JoinMessage
from tests.helpers import JOIN_CODE, RecordingSocket, make_ws_test_config


@asynccontextmanager
async def classroom(*, depth=50, watermark=128, runner=None, recording_dir=None):
    config = make_ws_test_config()
    if recording_dir is not None:
        config.recording.out_dir = str(recording_dir)
    config.history_resend = depth
    config.limits.mt_replay_watermark = watermark
    roster = Roster(config.limits)
    pipeline = Pipeline(
        roster, config, FakeASREngine(), FakeTranslationEngine(["en", "zh"]), mt_runner=runner,
    )
    lesson = Lesson(pipeline, config, join_code=JOIN_CODE)
    await pipeline.start()
    try:
        yield pipeline.captions, roster, lesson
        await pipeline.drain(timeout=5)
    finally:
        await lesson.shutdown()
        await pipeline.stop()


async def join(lesson, lang, *, last_seq=None):
    socket = RecordingSocket()
    msg = JoinMessage(type="join", role="student", lang=lang, code=JOIN_CODE, last_seq=last_seq)
    client = await lesson.join(socket, None, msg, "test-ip")
    assert client is not None
    return client, socket


class GatedMT:
    def __init__(self, hold="en", fail=None):
        self.hold = hold
        self.fail = fail
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = []

    def release_and_hold_next(self, lang):
        self.release.set()
        self.hold = lang
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, operation, *, timeout):
        if not isinstance(operation, partial):
            return InferenceSucceeded(operation(), 1)
        lang = operation.args[1]
        self.calls.append(lang)
        if lang == self.hold:
            self.started.set()
            await asyncio.wait_for(self.release.wait(), 3)
        if lang == self.fail:
            return InferenceTimedOut()
        return InferenceSucceeded(operation(), 1)

    async def aclose(self):
        self.release.set()


def append(delivery, number):
    return delivery.history.append(
        t_start=number - 1, t_end=number, text_ja=f"説明{number}です。", asr_ms=1,
    )


def captions(socket):
    return [(m["seq"], m["lang"]) for m in socket.sent if m["type"] == "caption"]


@pytest.mark.parametrize("depth, watermark, changes", [
    (2, 128, ["zh"]),
    (2, 1, ["zh"]),
    (2, 128, ["zh", "en", "zh"]),
    (50, 128, ["zh"]),
])
def test_language_change_keeps_promised_replay_outside_history(depth, watermark, changes):
    async def scenario():
        socket = RecordingSocket()
        async with classroom(depth=depth, watermark=watermark) as (delivery, roster, _):
            for seq in range(1, depth + 1):
                append(delivery, seq)
            client = await roster.add(socket, "student", "en")
            await delivery.replay_history(client, last_seq=0)
            await delivery.publish(append(delivery, depth + 1), closed_at=time.monotonic())
            for lang in changes:
                delivery.set_language(client, lang)

        assert socket.closed_with is None
        assert sorted(captions(socket)) == [(seq, "zh") for seq in range(1, depth + 2)]

    asyncio.run(scenario())


@pytest.mark.parametrize("watermark, late_lang, queued_lang", [
    (128, "en", "zh"),
    (1, "zh", None),
    (128, "zh", "zh"),
])
def test_join_during_translation_gets_all_live_captions_in_order(watermark, late_lang, queued_lang):
    async def scenario():
        runner = GatedMT(hold="zh" if late_lang == "en" else "en")
        async with classroom(watermark=watermark, runner=runner) as (delivery, _, lesson):
            _, original = await join(lesson, "en")
            if late_lang == "en":
                await join(lesson, "zh")
            await delivery.publish(append(delivery, 1), closed_at=time.monotonic())
            await asyncio.wait_for(runner.started.wait(), 2)
            if queued_lang and late_lang == "zh":
                await join(lesson, queued_lang, last_seq=0)
            await delivery.publish(append(delivery, 2), closed_at=time.monotonic())
            _, late = await join(lesson, late_lang)
            runner.release.set()

        assert captions(original) == [(1, "en"), (2, "en")]
        assert captions(late) == [(1, late_lang), (2, late_lang)]
        assert sorted(runner.calls) == ["en", "en", "zh", "zh"]

    asyncio.run(scenario())


@pytest.mark.parametrize("switch", [False, True])
def test_live_failure_is_reported_once_and_new_connection_can_retry(switch):
    async def scenario():
        lang = "zh" if switch else "en"
        runner = GatedMT(fail=lang)
        async with classroom(runner=runner) as (delivery, _, lesson):
            client, socket = await join(lesson, "en")
            if switch:
                await join(lesson, "zh")
            await delivery.publish(append(delivery, 1), closed_at=time.monotonic())
            await asyncio.wait_for(runner.started.wait(), 2)
            if switch:
                await lesson.set_lang(client, "zh")
            else:
                _, socket = await join(lesson, "en", last_seq=0)
            runner.release.set()
            await delivery.drain(timeout=5)
            failed_calls = runner.calls.copy()
            runner.fail = None
            _, retry = await join(lesson, lang, last_seq=0)

        assert failed_calls == (["en", "zh"] if switch else ["en"])
        assert captions(socket) == [(1, lang)]
        assert next(m for m in socket.sent if m["type"] == "caption")["untranslated"]
        assert captions(retry) == [(1, lang)]
        assert not next(m for m in retry.sent if m["type"] == "caption")["untranslated"]

    asyncio.run(scenario())


@pytest.mark.parametrize("first, second", [("en", "zh"), ("zh", "en")])
@pytest.mark.parametrize("route, failure", [
    ("replay", None),
    ("replay", "first"),
    ("replay", "second"),
    ("post_end_replay", None),
    ("refresh", None),
])
def test_returning_to_a_completed_history_translation_after_end(tmp_path, first, second, route, failure):
    async def scenario():
        fail = {"first": first, "second": second, None: None}[failure]
        runner = GatedMT(hold=first, fail=fail)
        async with classroom(runner=runner, recording_dir=tmp_path) as (delivery, _, lesson):
            lesson.set_recording(True)
            await lesson.control("start")
            old, _ = await join(lesson, first)
            await lesson.leave(old)
            utterance = append(delivery, 1)
            assert lesson.pipeline.on_utterance is not None
            lesson.pipeline.on_utterance(utterance)
            await delivery.publish(utterance, closed_at=time.monotonic())
            if route != "replay":
                saved = await lesson.control("end")
            if route == "refresh":
                client, socket = await join(lesson, second)
                await lesson.set_lang(client, first)
            else:
                client, socket = await join(lesson, first, last_seq=0)
            await asyncio.wait_for(runner.started.wait(), 2)
            if route == "replay":
                saved = await lesson.control("end")
            await lesson.set_lang(client, second)
            runner.release_and_hold_next(second)
            await asyncio.wait_for(runner.started.wait(), 2)
            await lesson.set_lang(client, first)
            if fail != second:
                _, peer = await join(lesson, second, last_seq=0)
            runner.release.set()

        assert runner.calls == [first, second]
        assert captions(socket) == [(1, first)]
        caption, = (m for m in socket.sent if m["type"] == "caption")
        assert caption["untranslated"] == (fail == first)
        if fail != first:
            assert caption["text"] == f"[{first}] {utterance.text_ja}"
        if fail != second:
            assert captions(peer) == [(1, second)]
            other, = (m for m in peer.sent if m["type"] == "caption")
            assert not other["untranslated"]
            assert other["text"] == f"[{second}] {utterance.text_ja}"
        assert not utterance.translations
        assert saved is not None
        assert not json.loads((saved / "transcript.jsonl").read_text(encoding="utf-8"))["translations"]
        assert not any((saved / f"transcript.{lang}.md").exists() for lang in (first, second))

    asyncio.run(scenario())


@pytest.mark.parametrize("refresh", [False, True])
def test_new_lesson_does_not_wait_for_previous_history_or_report_its_timeout(refresh):
    async def scenario():
        runner = GatedMT(hold="zh", fail="zh")
        async with classroom(runner=runner) as (delivery, roster, lesson):
            teacher = RecordingSocket()
            await roster.add(teacher, "teacher")
            append(delivery, 1)
            if refresh:
                client, socket = await join(lesson, "en")
                delivery.set_language(client, "zh")
            else:
                client, socket = await join(lesson, "zh", last_seq=0)
            await asyncio.wait_for(runner.started.wait(), 2)
            delivery.reset_lesson()
            delivery.set_language(client, "en")
            await delivery.publish(append(delivery, 2), closed_at=time.monotonic())
            try:
                await delivery.drain_live(timeout=1)
            finally:
                runner.release.set()

        assert captions(socket) == [(1, "en")]
        assert not [m for m in teacher.sent if m.get("code") == "mt_timeout"]
        assert next(m for m in socket.sent if m["type"] == "caption")["ja"] == "説明2です。"

    asyncio.run(scenario())
