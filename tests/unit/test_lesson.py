import asyncio
import json
from contextlib import asynccontextmanager
from functools import wraps

import pytest

from server import ws_protocol as proto
from server.asr.fake_engine import FakeASREngine
from server.connection import Connection
from server.lesson import Lesson
from server.mt.fake_engine import FakeTranslationEngine
from server.pipeline import Pipeline
from server.roster import Roster
from tests.helpers import (
    JOIN_CODE,
    RecordingSocket,
    TEACHER_CODE,
    make_ws_test_config,
    speech_pcm,
    utterance_bytes,
    wait_for,
)
from tests.unit.test_rate_limit import FakeClock


def run_async(test):
    @wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))
    return run


@asynccontextmanager
async def classroom(config=None, **kwargs):
    config = config or make_ws_test_config()
    pipeline = Pipeline(Roster(config.limits), config, FakeASREngine(),
                        FakeTranslationEngine(config.language_codes))
    lesson = Lesson(pipeline, config, join_code=JOIN_CODE, teacher_code=TEACHER_CODE, **kwargs)
    await pipeline.start()
    try:
        yield lesson
    finally:
        await pipeline.stop()
        lesson._recording_executor.shutdown(wait=True)


async def join(lesson, role="student", lang="en", current=None, socket=None, **kwargs):
    socket = socket or RecordingSocket()
    code = TEACHER_CODE if role == "teacher" else JOIN_CODE
    client = await lesson.join(socket, current, proto.JoinMessage(
        type="join", role=role, lang=lang, code=kwargs.pop("code", code), **kwargs
    ), "test-ip")
    return client, socket


async def speak(lesson, key=1000):
    for chunk in utterance_bytes(key):
        await lesson.pipeline.feed_audio(chunk)


@run_async
async def test_join_initial_state_and_validation():
    async with classroom() as lesson:
        client, socket = await join(lesson)
        msg = await wait_for(socket, "joined")
        assert (msg["seq_head"], msg["history_from"], msg["session_state"]) == (0, 1, "idle")
        assert [lang["code"] for lang in msg["languages"]] == ["en", "zh"]
        assert msg["speaking"] is False and msg["recording"] is False
        for options, reason in [({"code": "0000"}, "bad_code"),
                                ({"lang": "fr"}, "bad_lang"),
                                ({"lang": None}, "bad_lang")]:
            rejected, same = await join(lesson, current=client, socket=socket, **options)
            assert rejected is client
            assert (await wait_for(same, "join_rejected"))["reason"] == reason
        rejected, socket = await join(lesson, role="teacher", code="0000")
        assert rejected is None
        assert (await wait_for(socket, "join_rejected"))["reason"] == "bad_code"


@run_async
async def test_capacity_rejoin_and_teacher_do_not_consume_seats():
    config = make_ws_test_config()
    config.limits.max_students = 1
    async with classroom(config) as lesson:
        client, socket = await join(lesson)
        await wait_for(socket, "joined")
        current, _ = await join(lesson, current=client, socket=socket)
        assert current is not client
        await wait_for(socket, "joined")
        assert len(lesson.roster.students()) == 1
        rejected, other = await join(lesson)
        assert rejected is None
        assert (await wait_for(other, "join_rejected"))["reason"] == "full"
        teacher, _ = await join(lesson, role="teacher")
        assert teacher is not None


@run_async
async def test_same_socket_rejoin_keeps_session_updates_in_order():
    entered, release, rejoining = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class GatedSocket(RecordingSocket):
        async def send_json(self, data):
            if data.get("type") == "session" and data.get("state") == "live":
                entered.set()
                await release.wait()
            await super().send_json(data)

    async with classroom() as lesson:
        _, teacher = await join(lesson, role="teacher")
        socket = GatedSocket()
        old, _ = await join(lesson, socket=socket)
        await wait_for(socket, "joined")
        await lesson.control("start")
        await asyncio.wait_for(entered.wait(), 5)

        async def rejoin():
            rejoining.set()
            return await join(lesson, socket=socket, current=old)

        task = asyncio.create_task(rejoin())
        try:
            await rejoining.wait()
            await lesson.control("pause")
            await wait_for(teacher, "session", state="paused")
        finally:
            release.set()
        await task
        await lesson.roster.aclose()
        assert lesson.state == "paused"
        assert [m["state"] for m in socket.sent if m["type"] == "session"] == ["live", "paused"]
        assert [m["type"] for m in socket.sent] == ["joined", "session", "joined", "session"]


@run_async
async def test_rate_limit_clock_and_validation_order():
    clock = FakeClock()
    async with classroom(clock=clock) as lesson:
        for _ in range(5):
            _, socket = await join(lesson, code="0000", lang="fr")
            assert (await wait_for(socket, "join_rejected"))["reason"] == "bad_code"
        _, socket = await join(lesson)
        assert (await wait_for(socket, "join_rejected"))["reason"] == "rate_limited"
        clock.now = 60.0
        client, socket = await join(lesson)
        assert client is not None
        await wait_for(socket, "joined")
        for _ in range(4):
            await join(lesson, code="0000")
        _, socket = await join(lesson, lang="fr")
        assert (await wait_for(socket, "join_rejected"))["reason"] == "bad_lang"
        for _ in range(4):
            await join(lesson, code="0000")
        current, socket = await join(lesson)
        assert current is not None


@run_async
async def test_disconnect_auto_resume_and_repeated_leave():
    async with classroom() as lesson:
        _, student = await join(lesson)
        teacher, _ = await join(lesson, role="teacher")
        await lesson.control("start")
        await wait_for(student, "session", state="live")
        await lesson.roster.remove(teacher)
        await lesson.leave(teacher)
        await lesson.leave(teacher)
        await wait_for(student, "session", state="paused")
        assert lesson.auto_paused
        _, replacement = await join(lesson, role="teacher")
        assert (await wait_for(replacement, "joined"))["session_state"] == "paused"
        await wait_for(replacement, "session", state="live")
        await wait_for(student, "session", state="live")
        await speak(lesson)
        assert (await wait_for(student, "caption"))["seq"] == 1


@run_async
async def test_manual_pause_does_not_resume_and_ignores_audio():
    async with classroom() as lesson:
        _, student = await join(lesson)
        teacher, _ = await join(lesson, role="teacher")
        await lesson.control("start")
        await lesson.control("pause")
        await wait_for(student, "session", state="paused")
        await lesson.leave(teacher)
        _, replacement = await join(lesson, role="teacher")
        assert (await wait_for(replacement, "joined"))["session_state"] == "paused"
        await speak(lesson, 1000)
        await lesson.control("start")
        await speak(lesson, 2000)
        caption = await wait_for(student, "caption")
        assert caption["seq"] == 1 and caption["ja"] == "光合成には日光が必要です。"


@run_async
async def test_replaced_teacher_join_cannot_resume_after_current_teacher_leaves():
    closing, release = asyncio.Event(), asyncio.Event()

    class GatedCloseSocket(RecordingSocket):
        async def close(self, code=1000):
            if code == 4000:
                closing.set()
                await release.wait()
            await super().close(code)

    async with classroom() as lesson:
        _, student = await join(lesson)
        await join(lesson, role="teacher", socket=GatedCloseSocket())
        await lesson.control("start")
        await wait_for(student, "session", state="live")
        pending_join = asyncio.create_task(join(lesson, role="teacher"))
        try:
            await asyncio.wait_for(closing.wait(), 5)
            current, _ = await join(lesson, role="teacher")
            await lesson.leave(current)
            await wait_for(student, "session", state="paused")
            release.set()
            await asyncio.wait_for(pending_join, 5)

            assert lesson.roster.teacher() is None
            assert lesson.state == "paused"
            assert lesson.auto_paused
            assert [m["state"] for m in student.sent if m["type"] == "session"] == ["live", "paused"]

            replacement, socket = await join(lesson, role="teacher")
            assert (await wait_for(socket, "joined"))["session_state"] == "paused"
            await wait_for(student, "session", state="live")
            assert lesson.roster.teacher() is replacement
            assert lesson.state == "live"
            assert not lesson.auto_paused
            assert [m["state"] for m in student.sent if m["type"] == "session"] == ["live", "paused", "live"]
        finally:
            release.set()
            if not pending_join.done():
                pending_join.cancel()
            await asyncio.gather(pending_join, return_exceptions=True)


@pytest.mark.parametrize("closing", [False, True])
@run_async
async def test_teacher_arrives_while_previous_audio_is_flushing(tmp_path, closing):
    config = make_ws_test_config()
    config.recording.out_dir = str(tmp_path)
    async with classroom(config) as lesson:
        _, student = await join(lesson)
        old_teacher, _ = await join(lesson, role="teacher")
        await lesson.control("start")
        lesson.set_recording(True)
        first_id = lesson.lesson_id
        await speak(lesson)
        await wait_for(student, "caption", seq=1)

        entered = asyncio.Event()
        release = asyncio.Event()
        release_later_pause = asyncio.Event()
        arriving = asyncio.Event()
        flush = lesson.pipeline.flush_audio

        async def gated_flush():
            if entered.is_set():
                await release_later_pause.wait()
            else:
                entered.set()
                await release.wait()
            await flush()

        async def replace_teacher():
            arriving.set()
            _, new = await join(lesson, role="teacher")
            joined = await wait_for(new, "joined")
            # 先生画面で「一時停止」を押せるのは配信中だけ。
            if closing and joined["session_state"] == "live":
                await lesson.control("pause")
            return joined["session_state"]

        lesson.pipeline.flush_audio = gated_flush
        leaving = asyncio.create_task(
            lesson.control("end") if closing else lesson.leave(old_teacher)
        )
        await asyncio.wait_for(entered.wait(), 2)
        replacement = asyncio.create_task(replace_teacher())
        await arriving.wait()
        release.set()
        try:
            await asyncio.wait_for(leaving, 3)
        finally:
            release_later_pause.set()
        initial_state = await asyncio.wait_for(replacement, 3)

        if closing:
            assert initial_state == "ended"
            # 明示的に開始するまでは旧時限を復元できる。
            _, rejoined = await join(lesson, last_seq=0, lesson_id=first_id)
            initial = await wait_for(rejoined, "joined")
            assert initial["session_state"] == "ended"
            assert initial["lesson_id"] == first_id
            assert initial["seq_head"] == 1
            caption = await wait_for(rejoined, "caption", seq=1)
            assert caption["ja"] == FakeASREngine.PHRASES[1000]
            await lesson.control("start")
        assert lesson.state == "live" and not lesson.auto_paused
        assert (lesson.lesson_id != first_id) == closing
        await speak(lesson, 2000)
        await lesson.pipeline.drain(timeout=3)
        await lesson.control("end")
    assert saved_entries(tmp_path) == ([[1], [1]] if closing else [[1, 2]])
    distinct = [[FakeASREngine.PHRASES[key]] for key in (1000, 2000)]
    assert saved_texts(tmp_path) == (sorted(distinct) if closing else [distinct[0] + distinct[1]])


@run_async
async def test_teacher_last_wins_and_old_leave_cannot_pause():
    async with classroom() as lesson:
        teacher, old = await join(lesson, role="teacher")
        await lesson.control("start")
        current, new = await join(lesson, role="teacher")
        for _ in range(20):
            if old.closed_with == 4000:
                break
            await asyncio.sleep(0)
        assert old.closed_with == 4000
        await lesson.leave(teacher)
        assert lesson.roster.teacher() is current
        assert lesson.state == "live"
        assert (await wait_for(new, "joined"))["session_state"] == "live"


@run_async
async def test_same_ws_teacher_demotion_to_student_auto_pauses_live_lesson():
    async with classroom() as lesson:
        _, observer = await join(lesson)
        teacher, teacher_socket = await join(lesson, role="teacher")
        await lesson.control("start")
        await wait_for(observer, "session", state="live")

        demoted = await lesson.join(
            teacher_socket,
            teacher,
            proto.JoinMessage(type="join", role="student", code=JOIN_CODE, lang="en"),
            "127.0.0.1",
        )
        assert demoted is not None and demoted.role == "student"
        assert lesson.roster.teacher() is None
        assert lesson.state == "paused"
        assert lesson.auto_paused is True
        await wait_for(observer, "session", state="paused")
        await wait_for(teacher_socket, "session", state="paused")

        replacement, _ = await join(lesson, role="teacher")
        assert lesson.roster.teacher() is replacement
        assert lesson.state == "live"
        assert lesson.auto_paused is False
        await wait_for(observer, "session", state="live")


@run_async
async def test_pause_finalizes_speech_before_silence_without_waiting_for_asr():
    async with classroom() as lesson:
        _, socket = await join(lesson)
        await lesson.control("start")
        await lesson.pipeline.feed_audio(speech_pcm(2000, 0.5).tobytes())
        await lesson.control("pause")
        await wait_for(socket, "session", state="paused")
        assert (await wait_for(socket, "caption"))["ja"] == "光合成には日光が必要です。"
        assert not lesson.pipeline.speaking


@run_async
async def test_end_drains_last_utterance_and_writes_translation(tmp_path):
    config = make_ws_test_config()
    config.recording.out_dir = str(tmp_path)
    async with classroom(config) as lesson:
        _, student = await join(lesson)
        _, teacher = await join(lesson, role="teacher")
        lesson.set_recording(True)
        assert (await wait_for(student, "recording"))["on"]
        assert (await wait_for(teacher, "recording"))["on"]
        await lesson.control("start")
        await lesson.pipeline.feed_audio(speech_pcm(2000, 0.5).tobytes())
        saved = await lesson.control("end")
        assert saved is not None
        await wait_for(student, "session", state="ended")
        caption = await wait_for(student, "caption")
        assert caption["seq"] == 1
        contents = "\n".join(p.read_text(encoding="utf-8") for p in saved.glob("*"))
        assert caption["text"] in contents
        lesson.set_recording(False)
        assert not (await wait_for(student, "recording"))["on"]
        assert not (await wait_for(teacher, "recording"))["on"]


@run_async
async def test_set_lang_routes_next_caption_and_invalid_language_keeps_choice():
    async with classroom() as lesson:
        client, socket = await join(lesson)
        await lesson.control("start")
        await lesson.set_lang(client, "fr")
        assert (await wait_for(socket, "error"))["code"] == "bad_lang"
        await speak(lesson)
        assert (await wait_for(socket, "caption"))["lang"] == "en"
        await lesson.set_lang(client, "zh")
        await speak(lesson, 2000)
        assert (await wait_for(socket, "caption"))["lang"] == "zh"


@pytest.mark.parametrize("last_seq", range(6))
@run_async
async def test_replay_is_exact_missing_range(last_seq):
    async with classroom() as lesson:
        _, teacher = await join(lesson, role="teacher")
        await lesson.control("start")
        for seq in range(1, 6):
            await speak(lesson)
            await wait_for(teacher, "asr_final", seq=seq)
        _, socket = await join(lesson, last_seq=last_seq)
        assert (await wait_for(socket, "joined"))["seq_head"] == 5
        replay = [await wait_for(socket, "caption") for _ in range(5 - last_seq)]
        assert [c["seq"] for c in replay] == list(range(last_seq + 1, 6))
        assert all(c["delay_ms"] == 0 for c in replay)
        await speak(lesson, 2000)
        assert (await wait_for(socket, "caption"))["seq"] == 6


@run_async
async def test_replay_mixes_cached_and_untranslated_and_respects_history_limit():
    config = make_ws_test_config()
    config.history_resend = 2
    async with classroom(config) as lesson:
        _, teacher = await join(lesson, role="teacher")
        observer, socket = await join(lesson)
        await lesson.control("start")
        for seq in (1, 2):
            await speak(lesson)
            await wait_for(socket, "caption", seq=seq)
        await lesson.leave(observer)
        await speak(lesson, 2000)
        await wait_for(teacher, "asr_final", seq=3)
        _, socket = await join(lesson, last_seq=0)
        initial = await wait_for(socket, "joined")
        assert initial["history_from"] == 2
        replay = [await wait_for(socket, "caption") for _ in range(2)]
        assert [c["seq"] for c in replay] == [2, 3]
        assert all(c["text"].startswith("[en]") for c in replay)


@run_async
async def test_default_recording_off_writes_nothing(tmp_path):
    config = make_ws_test_config()
    config.recording.out_dir = str(tmp_path)
    async with classroom(config) as lesson:
        _, student = await join(lesson)
        await lesson.control("start")
        await speak(lesson)
        await wait_for(student, "caption")
        assert await lesson.control("end") is None
        assert not list(tmp_path.iterdir())


@run_async
async def test_join_reports_current_recording_and_speaking():
    async with classroom() as lesson:
        lesson.set_recording(True)
        await lesson.control("start")
        await lesson.pipeline.feed_audio(speech_pcm(1000, 0.3).tobytes())
        _, student = await join(lesson)
        initial = await wait_for(student, "joined")
        assert initial["recording"] and initial["speaking"]
        assert initial["session_state"] == "live"


@run_async
async def test_pause_notification_precedes_pending_asr_completion():
    import threading
    from server.asr.base import ASRResult

    entered, release = threading.Event(), threading.Event()
    class GatedASR(FakeASREngine):
        def transcribe(self, pcm16, sample_rate):
            entered.set()
            release.wait(5)
            return ASRResult(text="光合成には日光が必要です。")

    config = make_ws_test_config()
    pipeline = Pipeline(Roster(config.limits), config, GatedASR(),
                        FakeTranslationEngine(config.language_codes))
    lesson = Lesson(pipeline, config, join_code=JOIN_CODE)
    await pipeline.start()
    try:
        _, student = await join(lesson)
        await lesson.control("start")
        await speak(lesson, 2000)
        async with asyncio.timeout(3):
            while not entered.is_set():
                await asyncio.sleep(0.001)
        await asyncio.wait_for(lesson.control("pause"), timeout=0.2)
        await wait_for(student, "session", state="paused")
        assert not any(m["type"] == "caption" for m in student.sent)
        release.set()
        await wait_for(student, "caption", seq=1)
    finally:
        release.set()
        await pipeline.stop()


def recording_config(tmp_path):
    config = make_ws_test_config()
    config.recording.default_on = True
    config.recording.out_dir = str(tmp_path)
    return config


@run_async
async def test_shutdown_keeps_captions_delivered_while_saving_a_partial_record(tmp_path, monkeypatch):
    from threading import Event

    from server.recorder import load_jsonl_entries

    waiting, second, third, writing, finish = (Event() for _ in range(5))
    async with classroom(recording_config(tmp_path), recording_wait_s=0.1) as lesson:
        _, student = await join(lesson)
        await lesson.control("start")
        await speak(lesson)
        first_caption = await wait_for(student, "caption", seq=1)
        asr = lesson.pipeline._asr
        transcribe = asr.transcribe
        write_markdown = lesson._recorder._write_markdown

        def delay_recognition(pcm, rate):
            if not waiting.is_set():
                waiting.set()
                assert second.wait(5)
            else:
                assert third.wait(5)
            return transcribe(pcm, rate)

        def delay_save(*args, **kwargs):
            writing.set()
            assert finish.wait(5)
            return write_markdown(*args, **kwargs)

        monkeypatch.setattr(asr, "transcribe", delay_recognition)
        monkeypatch.setattr(lesson._recorder, "_write_markdown", delay_save)
        try:
            await speak(lesson, 2000)
            await speak(lesson, 3000)
            assert await asyncio.to_thread(waiting.wait, 2)
            stopping = asyncio.create_task(lesson.shutdown())
            assert await asyncio.to_thread(writing.wait, 2)
            second.set()
            second_caption = await wait_for(student, "caption", seq=2)
            finish.set()
            await asyncio.wait_for(stopping, 3)
        finally:
            second.set()
            third.set()
            finish.set()

    saved, = tmp_path.glob("*/transcript.jsonl")
    assert second_caption["ja"] in saved.with_name("transcript.ja.md").read_text(encoding="utf-8")
    assert second_caption["text"] in saved.with_name("transcript.en.md").read_text(encoding="utf-8")
    assert [(r["seq"], r["ja"], r["translations"]["en"]["text"]) for r in load_jsonl_entries(saved)] == [
        (c["seq"], c["ja"], c["text"]) for c in (first_caption, second_caption)
    ]


@pytest.mark.parametrize("route", ["switch", "join"])
@run_async
async def test_history_requested_after_end_during_publication_is_not_recorded(
    tmp_path, monkeypatch, route,
):
    from threading import Event

    writing, finish = Event(), Event()
    async with classroom(recording_config(tmp_path)) as lesson:
        client, student = await join(lesson)
        await lesson.control("start")
        await speak(lesson)
        await wait_for(student, "caption", seq=1, lang="en")
        publish = lesson._recorder._write_markdown

        def hold(*args, **kwargs):
            writing.set()
            assert finish.wait(8)
            return publish(*args, **kwargs)

        monkeypatch.setattr(lesson._recorder, "_write_markdown", hold)
        ending = asyncio.create_task(lesson.control("end"))
        try:
            assert await asyncio.to_thread(writing.wait, 3)
            if route == "switch":
                await lesson.set_lang(client, "zh")
            else:
                _, student = await join(lesson, lang="zh", last_seq=0, lesson_id=lesson.lesson_id)
            shown = await wait_for(student, "caption", seq=1, lang="zh")
            assert not shown["untranslated"]
        finally:
            finish.set()
            await asyncio.wait_for(ending, 3)
    saved, = tmp_path.glob("*/transcript.jsonl")
    assert set(json.loads(saved.read_text(encoding="utf-8"))["translations"]) == {"en"}
    assert not saved.with_name("transcript.zh.md").exists()


@pytest.mark.parametrize("viewer_rejoins", [False, True])
@pytest.mark.parametrize("order", ["save_first", "viewer_only", "resume_during_view", "resume_after_view"])
@run_async
async def test_post_end_switch_does_not_claim_another_students_interrupted_switch(
    tmp_path, monkeypatch, viewer_rejoins, order,
):
    from threading import Event

    publishing, allow_write, translating, allow_translation = (Event() for _ in range(4))
    async with classroom(recording_config(tmp_path), recording_wait_s=1) as lesson:
        owner, student = await join(lesson)
        viewer, screen = await join(lesson)
        await lesson.control("start")
        await speak(lesson)
        for socket in (student, screen):
            await wait_for(socket, "caption", seq=1, lang="en")
        await lesson.set_lang(owner, "zh")
        await lesson.leave(owner)
        mt = lesson.pipeline.captions._mt
        translate = mt.translate
        publish = lesson._recorder._write_markdown

        def hold_write(*args, **kwargs):
            publishing.set()
            assert allow_write.wait(8)
            return publish(*args, **kwargs)

        def hold_translation(text, lang):
            translating.set()
            assert allow_translation.wait(8)
            return translate(text, lang)

        monkeypatch.setattr(lesson._recorder, "_write_markdown", hold_write)
        monkeypatch.setattr(mt, "translate", hold_translation)
        ending = asyncio.create_task(lesson.control("end"))
        try:
            assert await asyncio.to_thread(publishing.wait, 3)
            if viewer_rejoins:
                await lesson.leave(viewer)
                viewer, screen = await join(lesson, lang="en", last_seq=0, lesson_id=lesson.lesson_id)
            resumed = None
            calls = lesson.pipeline.captions.metrics().calls
            await lesson.set_lang(viewer, "zh")
            assert await asyncio.to_thread(translating.wait, 3)
            if order == "save_first":
                allow_write.set()
                assert await asyncio.wait_for(ending, 3) is not None
            if order == "resume_during_view":
                _, resumed = await join(lesson, lang="zh", last_seq=0, lesson_id=lesson.lesson_id)
            allow_translation.set()
            shown = await wait_for(screen, "caption", seq=1, lang="zh")
            assert not shown["untranslated"]
            if order == "resume_after_view":
                _, resumed = await join(lesson, lang="zh", last_seq=0, lesson_id=lesson.lesson_id)
            if resumed is not None:
                switched = await wait_for(resumed, "caption", seq=1, lang="zh")
                assert switched["text"] == shown["text"]
            assert lesson.pipeline.captions.metrics().calls - calls == 1
        finally:
            allow_write.set()
            allow_translation.set()
            await asyncio.wait_for(ending, 3)
            await asyncio.wait_for(asyncio.shield(lesson._recording_task), 3)

    saved, = tmp_path.glob("*/transcript.jsonl")
    translations = json.loads(saved.read_text(encoding="utf-8"))["translations"]
    markdown = saved.with_name("transcript.zh.md")
    if order in ("save_first", "viewer_only"):
        assert set(translations) == {"en"}
        assert not markdown.exists()
    else:
        assert translations["zh"]["text"] == shown["text"]
        assert shown["text"] in markdown.read_text(encoding="utf-8")


@pytest.mark.parametrize("cache_size", [0, 512])
@run_async
async def test_post_end_viewers_share_translations_without_changing_recording(tmp_path, cache_size):
    config = recording_config(tmp_path)
    config.mt.cache_size = cache_size
    async with classroom(config) as lesson:
        students = [await join(lesson) for _ in range(12)]
        await lesson.control("start")
        for seq in range(1, 4):
            await speak(lesson, 1000 * seq)
            await wait_for(students[0][1], "caption", seq=seq, lang="en")
        saved = await lesson.control("end")
        assert saved is not None
        before = lesson.pipeline.captions.metrics().calls
        for client, _ in students:
            await lesson.set_lang(client, "zh")
        for _, student in students:
            await wait_for(student, "caption", seq=3, lang="zh")
            replies = [m for m in student.sent if m["type"] == "caption" and m["lang"] == "zh"]
            assert [m["seq"] for m in replies] == [1, 2, 3]
            assert not any(m["untranslated"] for m in replies)
        assert lesson.pipeline.captions.metrics().calls - before == 3
        assert not (saved / "transcript.zh.md").exists()
        rows = (saved / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(rows) == 3 and all(set(json.loads(row)["translations"]) == {"en"} for row in rows)


@pytest.mark.parametrize("route", ["join", "switch"])
@run_async
async def test_post_end_history_during_save_retry_is_not_recorded(tmp_path, monkeypatch, route):
    async with classroom(recording_config(tmp_path)) as lesson:
        client, student = await join(lesson)
        _, teacher = await join(lesson, role="teacher")
        await lesson.control("start")
        await speak(lesson)
        await wait_for(student, "caption", seq=1, lang="en")

        def fail_write(*args, **kwargs):
            raise OSError("temporary failure")

        with monkeypatch.context() as failure:
            failure.setattr(lesson._recorder, "_write_markdown", fail_write)
            await lesson.control("end")
            await wait_for(teacher, "error", code="recording_save_failed")
        if route == "switch":
            await lesson.set_lang(client, "zh")
        else:
            _, student = await join(lesson, lang="zh", last_seq=0, lesson_id=lesson.lesson_id)
        caption = await wait_for(student, "caption", seq=1, lang="zh")
        assert not caption["untranslated"]
        await lesson.control("start")
        assert lesson.state == "live"
    saved, = tmp_path.glob("*/transcript.jsonl")
    assert set(json.loads(saved.read_text(encoding="utf-8"))["translations"]) == {"en"}
    assert not saved.with_name("transcript.zh.md").exists()


@pytest.mark.parametrize("source, target", [("en", "zh"), ("zh", "en")])
@pytest.mark.parametrize("both_switched", [True, False])
@pytest.mark.parametrize("cancel_first", [True, False])
@run_async
async def test_one_rejoined_student_cannot_cancel_the_other_students_switch(
    tmp_path, monkeypatch, source, target, cancel_first, both_switched,
):
    from threading import Event

    translating, release = Event(), Event()
    async with classroom(recording_config(tmp_path), recording_wait_s=0.3) as lesson:
        clients = [await join(lesson, lang=source) for _ in range(2)]
        await lesson.control("start")
        await speak(lesson)
        for _, student in clients:
            await wait_for(student, "caption", seq=1, lang=source)
        mt = lesson.pipeline.captions._mt
        translate = mt.translate

        def hold_change(text, lang):
            if lang == target:
                translating.set()
                assert release.wait(8)
            return translate(text, lang)

        monkeypatch.setattr(mt, "translate", hold_change)
        try:
            for client, _ in clients if both_switched else clients[:1]:
                await lesson.set_lang(client, target)
            assert await asyncio.to_thread(translating.wait, 3)
            for client, _ in clients:
                await lesson.leave(client)
            back = [
                await join(lesson, lang=target, last_seq=0, lesson_id=lesson.lesson_id)
                for _ in clients
            ]
            cancelled, remaining = back if cancel_first else reversed(back)
            await lesson.set_lang(cancelled[0], source)
            await asyncio.wait_for(lesson.control("end"), 3)
            release.set()
            switched = await wait_for(remaining[1], "caption", seq=1, lang=target)
            assert not switched["untranslated"]
            await asyncio.wait_for(asyncio.shield(lesson._recording_task), 3)
        finally:
            release.set()

    saved, = tmp_path.glob("*/transcript.jsonl")
    row = json.loads(saved.read_text(encoding="utf-8"))
    assert set(row["translations"]) == {source, target}
    assert row["translations"][target]["text"] == switched["text"]
    assert switched["text"] in saved.with_name(f"transcript.{target}.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("source, target", [("en", "zh"), ("zh", "en")])
@run_async
async def test_replay_and_refresh_for_one_student_leave_only_one_switch(
    tmp_path, monkeypatch, source, target,
):
    from threading import Event

    translating, release = Event(), Event()
    async with classroom(recording_config(tmp_path), recording_wait_s=1) as lesson:
        _, teacher = await join(lesson, role="teacher")
        await lesson.control("start")
        await speak(lesson)
        await wait_for(teacher, "asr_final", seq=1)
        mt = lesson.pipeline.captions._mt
        translate = mt.translate

        def hold_replay(text, lang):
            translating.set()
            assert release.wait(8)
            return translate(text, lang)

        monkeypatch.setattr(mt, "translate", hold_replay)
        try:
            client, _ = await join(lesson, lang=source, last_seq=0, lesson_id=lesson.lesson_id)
            assert await asyncio.to_thread(translating.wait, 3)
            await lesson.set_lang(client, target)
            await lesson.leave(client)
            back, _ = await join(lesson, lang=target, last_seq=0, lesson_id=lesson.lesson_id)
            await lesson.set_lang(back, source)
            await lesson.leave(back)
            await join(lesson, lang=target, last_seq=0, lesson_id=lesson.lesson_id)
            saved = await asyncio.wait_for(lesson.control("end"), 3)
            assert saved is not None
            assert not [m for m in teacher.sent if m.get("code") == "recording_pending"]
        finally:
            release.set()
    row = json.loads((saved / "transcript.jsonl").read_text(encoding="utf-8"))
    assert target not in row["translations"]


@pytest.mark.parametrize("rejoin_first", [False, True])
@pytest.mark.parametrize("other_switched", [False, True])
@pytest.mark.parametrize("write_first", [False, True])
@run_async
async def test_reverted_rejoin_keeps_only_the_other_students_own_switch(
    tmp_path, monkeypatch, rejoin_first, other_switched, write_first,
):
    from threading import Event

    translating, allow_translation, publishing, allow_write = (Event() for _ in range(4))
    async with classroom(recording_config(tmp_path), recording_wait_s=0.5) as lesson:
        owner, student = await join(lesson)
        other, viewer = await join(lesson)
        await lesson.control("start")
        for seq in range(1, 9):
            monkeypatch.setitem(FakeASREngine.PHRASES, 1000 * seq, f"第{seq}問を確認します。")
            await speak(lesson, 1000 * seq)
            for screen in (student, viewer):
                await wait_for(screen, "caption", seq=seq, lang="en")
        mt = lesson.pipeline.captions._mt
        translate = mt.translate
        publish = lesson._recorder._write_markdown

        def hold_translation(text, lang, *args):
            translating.set()
            assert allow_translation.wait(8)
            return translate(text, lang, *args)

        def hold_write(*args, **kwargs):
            publishing.set()
            assert allow_write.wait(8)
            return publish(*args, **kwargs)

        monkeypatch.setattr(mt, "translate", hold_translation)
        monkeypatch.setattr(lesson._recorder, "_write_markdown", hold_write)
        try:
            await lesson.set_lang(owner, "zh")
            assert await asyncio.to_thread(translating.wait, 3)
            if other_switched:
                await lesson.set_lang(other, "zh")
            if not rejoin_first:
                await lesson.leave(owner)
            resumed, _ = await join(lesson, lang="zh", last_seq=0, lesson_id=lesson.lesson_id)
            if rejoin_first:
                await lesson.leave(owner)
            await lesson.leave(other)
            await lesson.set_lang(resumed, "en")

            ending = asyncio.create_task(lesson.control("end"))
            assert await asyncio.to_thread(publishing.wait, 3)
            _, viewer = await join(lesson, lang="zh", last_seq=0, lesson_id=lesson.lesson_id)
            if write_first:
                allow_write.set()
                waited = await asyncio.wait_for(ending, 3) is None
            allow_translation.set()
            shown = [await wait_for(viewer, "caption", seq=seq, lang="zh") for seq in range(1, 9)]
            assert not any(c["untranslated"] for c in shown)
            allow_write.set()
            await asyncio.wait_for(ending, 3)
            await asyncio.wait_for(asyncio.shield(lesson._recording_task), 3)
        finally:
            allow_write.set()
            allow_translation.set()

    saved, = tmp_path.glob("*/transcript.jsonl")
    rows = [json.loads(line) for line in saved.read_text(encoding="utf-8").splitlines()]
    assert [row["seq"] for row in rows] == list(range(1, 9))
    if write_first:
        assert waited == other_switched
    assert all("en" in row["translations"] for row in rows)
    chinese = [row["translations"]["zh"]["text"] for row in rows if "zh" in row["translations"]]
    assert len(chinese) == (8 if other_switched else 0)
    markdown = saved.with_name("transcript.zh.md")
    assert markdown.exists() == other_switched
    if other_switched:
        assert chinese == [c["text"] for c in shown]
        text = markdown.read_text(encoding="utf-8")
        assert all(c["text"] in text for c in shown)


@pytest.mark.parametrize("source, target", [("en", "zh"), ("zh", "en")])
@pytest.mark.parametrize("leave_after_reverting", [False, True])
@run_async
async def test_cancelled_switch_does_not_block_end_on_another_students_replay(
    tmp_path, monkeypatch, source, target, leave_after_reverting,
):
    from threading import Event

    translating, release = Event(), Event()
    async with classroom(recording_config(tmp_path), recording_wait_s=1) as lesson:
        client, student = await join(lesson, lang=source)
        _, teacher = await join(lesson, role="teacher")
        await lesson.control("start")
        await speak(lesson)
        delivered = await wait_for(student, "caption", seq=1, lang=source)
        mt = lesson.pipeline.captions._mt
        translate = mt.translate

        def hold_history(text, lang):
            if lang == target:
                translating.set()
                assert release.wait(8)
            return translate(text, lang)

        monkeypatch.setattr(mt, "translate", hold_history)
        try:
            # 生徒Aが翻訳開始前に元の言語に戻した後、生徒Bが通常の履歴を要求する。
            await lesson.set_lang(client, target)
            await lesson.set_lang(client, source)
            if leave_after_reverting:
                await lesson.leave(client)
            await join(lesson, lang=target, last_seq=0, lesson_id=lesson.lesson_id)
            assert await asyncio.to_thread(translating.wait, 3)
            saved = await asyncio.wait_for(lesson.control("end"), 3)
            assert saved is not None
            await asyncio.wait_for(lesson.control("start"), 3)
            assert lesson.state == "live"
            assert not [m for m in teacher.sent if m.get("code") == "recording_pending"]
        finally:
            release.set()

    row, = (saved / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
    translations = json.loads(row)["translations"]
    assert set(translations) == {source}
    assert translations[source]["text"] == delivered["text"]


@pytest.mark.parametrize("source, target", [("en", "zh"), ("zh", "en")])
@pytest.mark.parametrize("order", ["write_first", "translation_first", "absent", "late_rejoin"])
@run_async
async def test_rejoined_switch_while_publishing_files_is_part_of_the_recording(
    tmp_path, monkeypatch, source, target, order,
):
    from threading import Event

    translating, allow_translation, publishing, allow_write = (Event() for _ in range(4))
    async with classroom(recording_config(tmp_path), recording_wait_s=0.5) as lesson:
        client, student = await join(lesson, lang=source)
        await lesson.control("start")
        await speak(lesson)
        original = await wait_for(student, "caption", seq=1, lang=source)
        mt = lesson.pipeline.captions._mt
        translate = mt.translate
        write_markdown = lesson._recorder._write_markdown

        def hold_translation(text, lang):
            if lang == target:
                translating.set()
                assert allow_translation.wait(8)
            return translate(text, lang)

        def hold_first_snapshot(*args, **kwargs):
            publishing.set()
            assert allow_write.wait(8)
            return write_markdown(*args, **kwargs)

        monkeypatch.setattr(mt, "translate", hold_translation)
        monkeypatch.setattr(lesson._recorder, "_write_markdown", hold_first_snapshot)
        try:
            await lesson.set_lang(client, target)
            assert await asyncio.to_thread(translating.wait, 3)
            await lesson.leave(client)
            ending = asyncio.create_task(lesson.control("end"))
            assert await asyncio.to_thread(publishing.wait, 3)
            if order in ("absent", "late_rejoin"):
                allow_translation.set()
                await lesson.pipeline.drain(timeout=3)
            if order != "absent":
                _, rejoined = await join(lesson, lang=target, last_seq=0, lesson_id=lesson.lesson_id)
            if order == "write_first":
                allow_write.set()
                # 再接続が保存中に成立した。訳が届く前の保存を確定扱いにしない。
                assert await asyncio.wait_for(ending, 3) is None
            allow_translation.set()
            if order != "absent":
                switched = await wait_for(rejoined, "caption", seq=1, lang=target)
                assert not switched["untranslated"]
            allow_write.set()
            await asyncio.wait_for(ending, 3)
            await asyncio.wait_for(asyncio.shield(lesson._recording_task), 3)
            await lesson.control("start")
            assert lesson.state == "live"
        finally:
            allow_write.set()
            allow_translation.set()

    saved, = tmp_path.glob("*/transcript.jsonl")
    line, = saved.read_text(encoding="utf-8").splitlines()
    translations = json.loads(line)["translations"]
    if order == "absent":
        assert set(translations) == {source}
        assert not saved.with_name(f"transcript.{target}.md").exists()
        return
    assert set(translations) == {source, target}
    for caption in (original, switched):
        lang = caption["lang"]
        assert translations[lang]["text"] == caption["text"]
        assert caption["text"] in saved.with_name(f"transcript.{lang}.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("rejoin", [None, "after_leave", "before_leave", "during_save"])
@run_async
async def test_end_keeps_a_requested_language_change_with_its_recording(tmp_path, monkeypatch, cancel, rejoin):
    from threading import Event

    entered, release = Event(), Event()
    async with classroom(recording_config(tmp_path)) as lesson:
        client, student = await join(lesson)
        _, teacher = await join(lesson, role="teacher")
        await lesson.control("start")
        await speak(lesson)
        english = await wait_for(student, "caption", seq=1, lang="en")
        mt = lesson.pipeline.captions._mt
        translate = mt.translate

        def slow_chinese(text, lang):
            if lang == "zh":
                entered.set()
                assert release.wait(5)
            return translate(text, lang)

        async def end_while_translating():
            with monkeypatch.context() as patch:
                patch.setattr(lesson, "_recording_wait_s", 0.2)
                assert await asyncio.wait_for(lesson.control("end"), 2) is None
            await wait_for(teacher, "session", state="ended")
            assert (await wait_for(teacher, "error"))["code"] == "recording_pending"

        monkeypatch.setattr(mt, "translate", slow_chinese)
        try:
            await lesson.set_lang(client, "zh")
            assert await asyncio.to_thread(entered.wait, 2)
            if rejoin == "during_save":
                await end_while_translating()
            if rejoin:
                old = client
                if rejoin == "after_leave":
                    await lesson.leave(old)
                client, student = await join(lesson, lang="zh", last_seq=0, lesson_id=lesson.lesson_id)
                if rejoin != "after_leave":
                    await lesson.leave(old)
            if cancel:
                ending = asyncio.create_task(lesson.control("end"))
                await wait_for(teacher, "session", state="ended")
                await lesson.leave(client)
                assert await asyncio.wait_for(ending, 2) is not None
            else:
                await end_while_translating()
                release.set()
                chinese = await wait_for(student, "caption", seq=1, lang="zh")
            await asyncio.wait_for(lesson.control("start"), 2)
            assert lesson.state == "live"
        finally:
            release.set()

    saved, = tmp_path.glob("*/transcript.jsonl")
    row, = saved.read_text(encoding="utf-8").splitlines()
    translations = json.loads(row)["translations"]
    assert translations["en"]["text"] == english["text"]
    if cancel:
        assert set(translations) == {"en"}
    else:
        assert translations["zh"]["text"] == chinese["text"]
        assert chinese["text"] in saved.with_name("transcript.zh.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("source, target", [("en", "zh"), ("zh", "en")])
@pytest.mark.parametrize("route", ["rejoin", "queued_ordinary", "congestion", "already_busy", "ordinary", "late"])
@run_async
async def test_end_records_only_switches_requested_before_live_drain(
    tmp_path, monkeypatch, source, target, route,
):
    from threading import Event

    from server.config import Language

    config = recording_config(tmp_path)
    congested = route in ("congestion", "already_busy")
    requested = congested or route in ("rejoin", "queued_ordinary")
    if congested:
        config.limits.mt_replay_watermark = 1
    if route == "queued_ordinary":
        config.languages.append(Language(code="ko", label="한국어"))
    live, release_live, replay, release_replay = (Event() for _ in range(4))
    release_ordinary = Event()
    history_requests = []
    async with classroom(config) as lesson:
        client, student = await join(lesson, lang=source)
        _, teacher = await join(lesson, role="teacher")
        await lesson.control("start")
        await speak(lesson)
        first = await wait_for(student, "caption", seq=1, lang=source)
        mt = lesson.pipeline.captions._mt
        translate = mt.translate

        def hold_translations(text, lang):
            if lang == source and text != first["ja"]:
                live.set()
                assert release_live.wait(10)
            if lang in (target, "ko") and text == first["ja"]:
                history_requests.append(lang)
                replay.set()
                release = release_replay if lang == target else release_ordinary
                assert release.wait(10)
            return translate(text, lang)

        monkeypatch.setattr(mt, "translate", hold_translations)
        try:
            await speak(lesson, 2000)
            assert await asyncio.to_thread(live.wait, 3)
            if congested:
                client, student = await join(lesson, lang=source, last_seq=0)
                if route == "congestion":
                    await lesson.set_lang(client, target)
                await speak(lesson, 3000)
                await wait_for(teacher, "asr_final", seq=3)
                if route == "already_busy":
                    for lang in (target, source, target):
                        await lesson.set_lang(client, lang)
            else:
                if requested:
                    await lesson.set_lang(client, target)
                if route == "queued_ordinary":
                    await join(lesson, lang="ko", last_seq=0)
                await lesson.leave(client)

            with monkeypatch.context() as patch:
                patch.setattr(lesson, "_recording_wait_s", 0.2)
                await lesson.control("end")
                assert (await wait_for(teacher, "error"))["code"] == "recording_pending"
            if not congested:
                client, student = await join(
                    lesson, lang=source if route == "late" else target, last_seq=0,
                )
                if route == "late":
                    await lesson.set_lang(client, target)
            release_live.set()
            assert await asyncio.to_thread(replay.wait, 3)
            assert history_requests == [target]
            if requested:
                with monkeypatch.context() as patch:
                    patch.setattr(lesson, "_recording_wait_s", 0.2)
                    await lesson.control("end")
                release_replay.set()
                switched = await wait_for(student, "caption", seq=1, lang=target)
                assert not switched["untranslated"]
            await asyncio.wait_for(lesson.control("start"), 3)
            assert lesson.state == "live"
        finally:
            release_live.set()
            release_replay.set()
            release_ordinary.set()

    saved, = tmp_path.glob("*/transcript.jsonl")
    rows = [json.loads(line) for line in saved.read_text(encoding="utf-8").splitlines()]
    assert [row["seq"] for row in rows] == ([1, 2, 3] if congested else [1, 2])
    translations = rows[0]["translations"]
    assert translations[source]["text"] == first["text"]
    if requested:
        assert set(translations) == {source, target}
        assert translations[target]["text"] == switched["text"]
        assert switched["text"] in saved.with_name(f"transcript.{target}.md").read_text(encoding="utf-8")
    else:
        assert set(translations) == {source}


@run_async
async def test_busy_switch_does_not_claim_earlier_unrequested_replays(tmp_path, monkeypatch):
    from threading import Event

    config = recording_config(tmp_path)
    config.limits.mt_replay_watermark = 1
    second, third, ordinary = (Event() for _ in range(3))
    allow_second, allow_third, allow_ordinary = (Event() for _ in range(3))
    async with classroom(config) as lesson:
        _, student = await join(lesson)
        _, teacher = await join(lesson, role="teacher")
        await lesson.control("start")
        await speak(lesson)
        first = await wait_for(student, "caption", seq=1)
        mt = lesson.pipeline.captions._mt
        translate = mt.translate

        def hold_translations(text, lang):
            if lang == "en":
                entered, release = (third, allow_third) if second.is_set() else (second, allow_second)
                entered.set()
                assert release.wait(10)
            elif text == first["ja"]:
                ordinary.set()
                assert allow_ordinary.wait(10)
            return translate(text, lang)

        monkeypatch.setattr(mt, "translate", hold_translations)
        try:
            await speak(lesson, 2000)
            assert await asyncio.to_thread(second.wait, 3)
            client, switching = await join(lesson, last_seq=1)
            await speak(lesson, 3000)
            await wait_for(teacher, "asr_final", seq=3)
            await lesson.set_lang(client, "zh")
            with monkeypatch.context() as patch:
                patch.setattr(lesson, "_recording_wait_s", 0.2)
                await lesson.control("end")
                assert (await wait_for(teacher, "error"))["code"] == "recording_pending"
            allow_second.set()
            delivered = await wait_for(switching, "caption", seq=2, lang="zh")
            assert await asyncio.to_thread(third.wait, 3)
            await lesson.leave(client)
            await join(lesson, lang="zh", last_seq=0)
            allow_third.set()
            assert await asyncio.to_thread(ordinary.wait, 3)
            with monkeypatch.context() as patch:
                patch.setattr(lesson, "_recording_wait_s", 2)
                await lesson.control("start")
            assert lesson.state == "live"
        finally:
            allow_second.set()
            allow_third.set()
            allow_ordinary.set()

    saved, = tmp_path.glob("*/transcript.jsonl")
    rows = [json.loads(line) for line in saved.read_text(encoding="utf-8").splitlines()]
    assert set(rows[0]["translations"]) == {"en"}
    assert rows[1]["translations"]["zh"]["text"] == delivered["text"]


def saved_entries(tmp_path):
    import json
    return sorted(
        [[json.loads(line)["seq"] for line in path.read_text(encoding="utf-8").splitlines()]
         for path in tmp_path.rglob("transcript.jsonl")]
    )


def saved_texts(tmp_path):
    import json
    return sorted(
        [[json.loads(line)["ja"] for line in path.read_text(encoding="utf-8").splitlines()]
         for path in tmp_path.rglob("transcript.jsonl")]
    )


@pytest.mark.parametrize("between_lessons", [(), ("pause",), ("pause", "end", "pause")])
@run_async
async def test_three_lessons_keep_separate_recordings(tmp_path, between_lessons):
    async with classroom(recording_config(tmp_path)) as lesson:
        for key in [1000, 2000, 3000]:
            if key != 1000:
                for action in between_lessons:
                    await lesson.control(action)
                    assert lesson.state == ("paused" if action == "pause" else "ended")
            await lesson.control("start")
            await speak(lesson, key)
            saved = await lesson.control("end")
            assert saved is not None
            before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
            assert await lesson.control("end") is None
            assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert saved_entries(tmp_path) == [[1], [1], [1]]
    assert saved_texts(tmp_path) == sorted(
        [[FakeASREngine.PHRASES[k]] for k in (1000, 2000, 3000)]
    )


@run_async
async def test_pause_resume_keeps_one_recording(tmp_path):
    async with classroom(recording_config(tmp_path)) as lesson:
        await lesson.control("start")
        await speak(lesson, 1000)
        await lesson.control("pause")
        await lesson.control("start")
        await speak(lesson, 2000)
        await lesson.control("end")
    assert saved_entries(tmp_path) == [[1, 2]]


@pytest.mark.parametrize("restart_action", ["start", "pause"])
@pytest.mark.parametrize("failure_type", [OSError, TimeoutError])
@run_async
async def test_restart_retries_failed_save_before_accepting_audio(
    tmp_path, monkeypatch, restart_action, failure_type
):
    from server.recorder import SessionRecorder

    async with classroom(recording_config(tmp_path)) as lesson:
        await lesson.control("start")
        await speak(lesson, 1000)
        with monkeypatch.context() as patch:
            def fail_write(self, *, final=True):
                raise failure_type("disk unavailable")
            patch.setattr(SessionRecorder, "write", fail_write)
            await lesson.control("end")
            for action in [restart_action, "pause", "start"]:
                await lesson.control(action)
                assert lesson.state == "ended"
                await speak(lesson, 2000)
        await lesson.control(restart_action)
        assert saved_entries(tmp_path) == [[1]]
        if restart_action == "pause":
            await lesson.control("start")
        await speak(lesson, 3000)
        await lesson.control("end")
    assert saved_entries(tmp_path) == [[1], [1]]
    assert saved_texts(tmp_path) == sorted([[FakeASREngine.PHRASES[1000]], [FakeASREngine.PHRASES[3000]]])


@pytest.mark.parametrize("failure", ["before_write", "after_jsonl"])
@pytest.mark.parametrize("capacity", [1, 64])
@run_async
async def test_rejoining_teacher_receives_failed_save_until_retry_succeeds(
    tmp_path, monkeypatch, failure, capacity
):
    from server.recorder import SessionRecorder

    config = recording_config(tmp_path)
    config.limits.send_queue_max = capacity
    async with classroom(config) as lesson:
        await lesson.control("start")
        await speak(lesson, 1000)
        with monkeypatch.context() as patch:
            def fail_write(*args, **kwargs):
                raise OSError("disk unavailable")
            method = "write" if failure == "before_write" else "_write_markdown"
            patch.setattr(SessionRecorder, method, fail_write)
            assert await lesson.control("end") is None
            student, observer = await join(lesson)
            await lesson.leave(student)
            assert [m["type"] for m in observer.sent] == ["joined"]
            assert "recording_save_error" not in observer.sent[0]

            reconnected = RecordingSocket()
            connection = Connection(reconnected, "test-ip", lesson, config.limits)
            async with connection.handling():
                await connection.receive(json.dumps({
                    "type": "join", "role": "teacher", "code": TEACHER_CODE,
                }))
            assert reconnected.closed_with is None
            assert [m["type"] for m in reconnected.sent] == ["joined"]
            assert reconnected.sent[0]["session_state"] == "ended"
            assert reconnected.sent[0]["recording_save_error"] == (
                "授業記録を保存できませんでした。保存先を確認し、もう一度「終了」を押してください。"
            )

        assert await lesson.control("end") is not None
        assert saved_entries(tmp_path) == [[1]]
        teacher, saved = await join(lesson, role="teacher")
        await lesson.leave(teacher)
        assert [m["type"] for m in saved.sent] == ["joined"]
        assert saved.sent[0]["session_state"] == "ended"
        assert saved.sent[0]["recording_save_error"] is None
        assert saved.closed_with is None

        await lesson.control("start")
        teacher, next_lesson = await join(lesson, role="teacher")
        await lesson.leave(teacher)
        assert [m["type"] for m in next_lesson.sent] == ["joined"]
        assert next_lesson.sent[0]["session_state"] == "live"
        assert next_lesson.sent[0]["recording_save_error"] is None


@pytest.mark.parametrize("result", ["absent", "pending", "success", "cancelled", "other_error"])
@run_async
async def test_join_without_failed_final_save_has_null_snapshot(result):
    async with classroom() as lesson:
        release = asyncio.Event()

        async def finish():
            await release.wait()
            if result == "other_error":
                raise RuntimeError("not a recording save failure")

        task = None
        if result != "absent":
            task = asyncio.create_task(finish())
            lesson._recording_task = task
            if result == "cancelled":
                task.cancel()
            elif result != "pending":
                release.set()
            if result != "pending":
                await asyncio.gather(task, return_exceptions=True)
        try:
            teacher, socket = await join(lesson, role="teacher")
            await lesson.leave(teacher)
            assert socket.sent[0]["recording_save_error"] is None
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@run_async
async def test_save_failure_during_teacher_replacement_is_delivered_once(tmp_path, monkeypatch):
    from server.recorder import SessionRecorder

    retiring, release_close, finishing, release_save = (asyncio.Event() for _ in range(4))

    class RetiringSocket(RecordingSocket):
        async def close(self, code=1000):
            retiring.set()
            await release_close.wait()
            await super().close(code)

    config = recording_config(tmp_path)
    config.limits.send_queue_max = 2
    async with classroom(config) as lesson:
        await lesson.control("start")
        await speak(lesson, 1000)
        await lesson.pipeline.drain(timeout=None)
        _, old = await join(lesson, role="teacher", socket=RetiringSocket())
        await wait_for(old, "joined")
        drain = lesson.pipeline.drain

        async def gated_drain(*args, **kwargs):
            finishing.set()
            await release_save.wait()
            return await drain(*args, **kwargs)

        def fail_write(*args, **kwargs):
            raise OSError("disk unavailable")

        monkeypatch.setattr(lesson.pipeline, "drain", gated_drain)
        monkeypatch.setattr(SessionRecorder, "write", fail_write)
        ending = asyncio.create_task(lesson.control("end"))
        replacing = None
        try:
            await asyncio.wait_for(finishing.wait(), 5)
            new = RecordingSocket()
            replacing = asyncio.create_task(join(lesson, role="teacher", socket=new))
            await asyncio.wait_for(retiring.wait(), 5)
            initial = await wait_for(new, "joined")
            release_save.set()
            await asyncio.wait_for(ending, 5)
            error = await wait_for(new, "error", code="recording_save_failed")
            release_close.set()
            teacher, _ = await asyncio.wait_for(replacing, 5)
            await lesson.leave(teacher)
            assert initial["recording_save_error"] is None
            assert [m["type"] for m in new.sent] == ["joined", "error"]
            assert error["message"].startswith("授業記録を保存できませんでした。")
            assert new.closed_with is None
        finally:
            release_save.set()
            release_close.set()
            await asyncio.gather(ending, *([replacing] if replacing else []), return_exceptions=True)
