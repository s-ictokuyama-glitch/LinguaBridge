"""授業記録（イシュー#18）のWS境界＋ファイル出力テスト。

記録の有無・形式・インジケーター・プライバシーをWS境界と実ファイルで検証する。
"""

from __future__ import annotations

import asyncio
import json
import queue
import threading
import time
from contextlib import asynccontextmanager

import pytest
import websockets

from server import event_loop, main
from server.publication import Publication
from server.asr.fake_engine import FakeASREngine
from server.config import RecordingConfig
from server.main import create_app
from server.mt.fake_engine import FakeTranslationEngine
from server.serving import ListenerSpec, start_listeners
from server.ws_protocol import AsrFinal, Caption, ErrorMsg, RecordingState, SessionStateMsg
from tests.helpers import (
    JOIN_CODE,
    PHRASE_1000,
    PHRASE_2000,
    PHRASE_3000,
    TEACHER_CODE,
    TestClient,
    chunks,
    join_student,
    join_teacher,
    make_ws_test_config,
    send_utterance,
    speech_pcm,
    start_session,
    wait_for,
)
from tests.listeners import receive


def make_app(tmp_path, *, default_on=False, asr=None, mt=None,
             strategy="simple", recording_wait_s=30):
    config = make_ws_test_config()
    config.recording = RecordingConfig(default_on=default_on, out_dir=str(tmp_path))
    config.turn.strategy = strategy
    return create_app(
        config, Publication(config.server),
        asr_engine=asr or FakeASREngine(),
        mt_engine=mt or FakeTranslationEngine(["en", "zh"]),
        join_code=JOIN_CODE, teacher_code=TEACHER_CODE,
        recording_wait_s=recording_wait_s,
    )


def set_recording(teacher, on: bool) -> None:
    teacher.send_json({"type": "recording", "on": on})


class InferenceGate:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def hold(self):
        self.entered.set()
        if not self.release.wait(4):
            raise TimeoutError("inference gate was not released")


class GatedASR(FakeASREngine):
    def __init__(self, key):
        super().__init__()
        self.key = key
        self.gate = InferenceGate()

    def transcribe(self, pcm16, sample_rate):
        result = super().transcribe(pcm16, sample_rate)
        if result.text == self.PHRASES[self.key]:
            self.gate.hold()
        return result


class GatedMT(FakeTranslationEngine):
    def __init__(self):
        super().__init__(["en"])
        self.gate = InferenceGate()

    def translate(self, text, target_lang):
        self.gate.hold()
        return super().translate(text, target_lang)


def transcript(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def wait_for_markdown(path, last_text):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            if (
                path.exists()
                and path.read_text(encoding="utf-8").endswith(last_text + "\n")
                and not any(path.parent.glob(".previous-*"))
            ):
                return
        except (PermissionError, FileNotFoundError):
            pass
        time.sleep(0.01)
    pytest.fail(f"{path.name} did not contain the final translation")


@pytest.mark.parametrize("strategy", ["simple", "morph"])
@pytest.mark.parametrize("restart", ["start", "pause"])
def test_late_asr_stays_with_ended_lesson(tmp_path, strategy, restart):
    asr = GatedASR(3000)
    app = make_app(tmp_path, default_on=True, asr=asr, strategy=strategy, recording_wait_s=0.1)
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as teacher, client.websocket_connect("/ws") as student:
            join_student(student, "en")
            join_teacher(teacher)
            start_session(teacher)
            send_utterance(teacher, 1000)
            wait_for(student, Caption, seq=1)
            for chunk in chunks(speech_pcm(3000, 0.4)):
                teacher.send_bytes(chunk)
            try:
                teacher.send_json({"type": "control", "action": "end"})
                wait_for(student, SessionStateMsg, state="ended")
                assert asr.gate.entered.wait(2)
                wait_for(teacher, ErrorMsg, code="recording_pending")
                (original,) = tmp_path.glob("*/transcript.jsonl")
                assert [entry["ja"] for entry in transcript(original)] == [PHRASE_1000]
                teacher.send_json({"type": "control", "action": restart})
                wait_for(teacher, ErrorMsg, code="recording_pending")
                with client.websocket_connect("/ws") as observer:
                    assert join_student(observer, "en").session_state == "ended"
            finally:
                asr.gate.release.set()

            wait_for(student, Caption, seq=2)
            wait_for_markdown(original.with_name("transcript.en.md"), f"[en] {PHRASE_3000}")
            assert [entry["ja"] for entry in transcript(original)] == [PHRASE_1000, PHRASE_3000]
            saved = {path.name: path.read_bytes() for path in original.parent.iterdir()}
            teacher.send_json({"type": "control", "action": restart})
            wait_for(teacher, SessionStateMsg, state="live" if restart == "start" else "paused")
            if restart == "pause":
                start_session(teacher)
            send_utterance(teacher, 2000)
            wait_for(student, Caption, seq=1, ja=PHRASE_2000)
            teacher.send_json({"type": "control", "action": "end"})
            set_recording(teacher, False)
            wait_for(teacher, RecordingState, on=False)
            (next_lesson,) = set(tmp_path.glob("*/transcript.jsonl")) - {original}
            assert [entry["ja"] for entry in transcript(next_lesson)] == [PHRASE_2000]
            assert saved == {path.name: path.read_bytes() for path in original.parent.iterdir()}


def test_late_mt_updates_provisional_recording(tmp_path):
    mt = GatedMT()
    app = make_app(tmp_path, default_on=True, mt=mt, recording_wait_s=0.1)
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as teacher, client.websocket_connect("/ws") as student:
            join_student(student, "en")
            join_teacher(teacher)
            start_session(teacher)
            send_utterance(teacher, 1000)
            try:
                wait_for(teacher, AsrFinal, seq=1)
                assert mt.gate.entered.wait(2)
                teacher.send_json({"type": "control", "action": "end"})
                wait_for(teacher, ErrorMsg, code="recording_pending")
                (saved,) = tmp_path.glob("*/transcript.jsonl")
                assert transcript(saved)[0]["translations"] == {}
            finally:
                mt.gate.release.set()
            wait_for(student, Caption, seq=1)
            wait_for_markdown(saved.with_name("transcript.en.md"), f"[en] {PHRASE_1000}")
            assert transcript(saved)[0]["translations"]["en"]["text"] == f"[en] {PHRASE_1000}"
            assert list(tmp_path.glob("*/transcript.jsonl")) == [saved]


@pytest.mark.parametrize("strategy", ["simple", "morph"])
def test_end_saves_both_pending_segments(tmp_path, strategy):
    asr = GatedASR(1000)
    app = make_app(tmp_path, default_on=True, asr=asr, strategy=strategy, recording_wait_s=0.1)
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as teacher, client.websocket_connect("/ws") as student:
            join_student(student, "en")
            join_teacher(teacher)
            start_session(teacher)
            try:
                send_utterance(teacher, 1000)
                assert asr.gate.entered.wait(2)
                for chunk in chunks(speech_pcm(2000, 0.4)):
                    teacher.send_bytes(chunk)
                teacher.send_json({"type": "control", "action": "end"})
                wait_for(teacher, ErrorMsg, code="recording_pending")
                assert list(tmp_path.iterdir()) == []
            finally:
                asr.gate.release.set()
            wait_for(student, Caption, seq=2)
            start_session(teacher)
            (saved,) = tmp_path.glob("*/transcript.jsonl")
            entries = transcript(saved)
            assert [entry["ja"] for entry in entries] == [PHRASE_1000, PHRASE_2000]
            assert all(entry["translations"]["en"]["text"] for entry in entries)


def test_recording_off_still_blocks_restart_while_old_asr_is_pending(tmp_path):
    asr = GatedASR(3000)
    app = make_app(tmp_path, asr=asr, strategy="morph", recording_wait_s=0.1)
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as teacher, client.websocket_connect("/ws") as student:
            join_student(student, "en")
            join_teacher(teacher)
            start_session(teacher)
            for chunk in chunks(speech_pcm(3000, 0.4)):
                teacher.send_bytes(chunk)
            try:
                teacher.send_json({"type": "control", "action": "end"})
                wait_for(student, SessionStateMsg, state="ended")
                assert asr.gate.entered.wait(2)
                teacher.send_json({"type": "control", "action": "start"})
                wait_for(teacher, ErrorMsg, code="recording_pending")
            finally:
                asr.gate.release.set()
            wait_for(student, Caption, seq=1)
            start_session(teacher)
            assert list(tmp_path.iterdir()) == []
            set_recording(teacher, True)
            send_utterance(teacher, 2000)
            wait_for(student, Caption, seq=1, ja=PHRASE_2000)
            teacher.send_json({"type": "control", "action": "end"})
            set_recording(teacher, False)
            wait_for(teacher, RecordingState, on=False)
            (saved,) = tmp_path.glob("*/transcript.jsonl")
            assert [entry["ja"] for entry in transcript(saved)] == [PHRASE_2000]


def test_failed_background_save_retries_in_the_provisional_directory(tmp_path):
    mt = GatedMT()
    app = make_app(tmp_path, default_on=True, mt=mt, recording_wait_s=0.1)
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as teacher, client.websocket_connect("/ws") as student:
            join_student(student, "en")
            join_teacher(teacher)
            start_session(teacher)
            send_utterance(teacher, 1000)
            try:
                assert mt.gate.entered.wait(2)
                teacher.send_json({"type": "control", "action": "end"})
                wait_for(teacher, ErrorMsg, code="recording_pending")
                (provisional,) = tmp_path.glob("*/transcript.jsonl")
                blocked = provisional.with_name("transcript.en.md")
                blocked.mkdir()
            finally:
                mt.gate.release.set()
            wait_for(teacher, ErrorMsg, code="recording_save_failed")
            teacher.send_json({"type": "control", "action": "start"})
            wait_for(teacher, ErrorMsg, code="recording_save_failed")
            blocked.rmdir()
            start_session(teacher)
            assert list(tmp_path.glob("*/transcript.jsonl")) == [provisional]
            assert transcript(provisional)[0]["translations"]["en"]["text"] == f"[en] {PHRASE_1000}"


@pytest.mark.parametrize("action", ["start", "pause"])
def test_two_teachers_waiting_to_restart_share_one_lesson_rotation(tmp_path, action):
    asr = GatedASR(3000)
    app = make_app(tmp_path, default_on=True, asr=asr, recording_wait_s=1)
    starts = queue.SimpleQueue()

    async def observed_app(scope, receive, send):
        async def observe_start():
            frame = await receive()
            if frame.get("text"):
                message = json.loads(frame["text"])
                if message.get("type") == "control" and message.get("action") in ("start", "pause"):
                    asyncio.get_running_loop().call_soon(starts.put, None)
            return frame
        await app(scope, observe_start, send)

    with TestClient(observed_app) as client:
        with client.websocket_connect("/ws") as old, client.websocket_connect("/ws") as student:
            join_student(student, "en")
            join_teacher(old)
            start_session(old)
            starts.get(timeout=2)
            wait_for(student, SessionStateMsg, state="live")
            try:
                send_utterance(old, 3000)
                assert asr.gate.entered.wait(2)
                old.send_json({"type": "control", "action": "end"})
                wait_for(old, ErrorMsg, code="recording_pending")
                old.send_json({"type": "control", "action": "start"})
                starts.get(timeout=2)
                with client.websocket_connect("/ws") as teacher:
                    assert join_teacher(teacher).session_state == "ended"
                    teacher.send_json({"type": "control", "action": action})
                    starts.get(timeout=2)
                    asr.gate.release.set()

                    frames = []
                    set_recording(teacher, True)
                    wait_for(student, RecordingState, on=True, received=frames)
                    assert [msg.state for msg in frames
                            if isinstance(msg, SessionStateMsg) and msg.state != "ended"] == [
                        "live" if action == "start" else "paused"
                    ]
                    if action == "pause":
                        start_session(teacher)
                        wait_for(student, SessionStateMsg, state="live", received=frames)
                    send_utterance(teacher, 2000)
                    wait_for(student, Caption, seq=1, ja=PHRASE_2000, received=frames)
                    live_count = sum(isinstance(msg, SessionStateMsg) and msg.state == "live"
                                     for msg in frames)
                    assert live_count == 1
                    teacher.send_json({"type": "control", "action": "end"})
                    set_recording(teacher, False)
                    wait_for(teacher, RecordingState, on=False)
                    assert sorted([entry["seq"] for entry in transcript(path)]
                                  for path in tmp_path.glob("*/transcript.jsonl")) == [[1], [1]]
                    assert sorted([entry["ja"] for entry in transcript(path)]
                                  for path in tmp_path.glob("*/transcript.jsonl")) == sorted([[PHRASE_3000], [PHRASE_2000]])
            finally:
                asr.gate.release.set()


@pytest.mark.parametrize("expires", [False, True])
def test_listener_shutdown_flushes_records_and_delivers_before_socket_close(
    tmp_path, monkeypatch, expires,
):
    asr = GatedASR(2000) if expires else FakeASREngine()
    app = make_app(tmp_path, default_on=True, asr=asr, recording_wait_s=0.1 if expires else 30)

    @asynccontextmanager
    async def loopback_listeners(app, _specs, **kwargs):
        specs = [ListenerSpec("127.0.0.1", 0, lifespan=True), ListenerSpec("127.0.0.1", 0)]
        async with start_listeners(app, specs, install_signals=False, **kwargs) as running:
            teacher_port, student_port = running.ports
            async with (websockets.connect(f"ws://127.0.0.1:{teacher_port}/ws") as teacher,
                        websockets.connect(f"ws://127.0.0.1:{student_port}/ws") as student):
                await teacher.send(json.dumps({"type": "join", "role": "teacher", "code": TEACHER_CODE}))
                await student.send(json.dumps({"type": "join", "role": "student", "code": JOIN_CODE, "lang": "en"}))
                await receive(teacher, "joined")
                await receive(student, "joined")
                await teacher.send(json.dumps({"type": "control", "action": "start"}))
                await receive(student, "session", state="live")
                for chunk in chunks(speech_pcm(2000, 0.4)):
                    await teacher.send(chunk)
                await receive(student, "speaking", on=True)

                try:
                    running.stop()
                    await receive(teacher, "session", state="live")
                    await receive(teacher, "session", state="ended")
                    await receive(student, "session", state="ended")
                    if expires:
                        assert await asyncio.to_thread(asr.gate.entered.wait, 2)
                    else:
                        await receive(teacher, "asr_final", seq=1, ja=PHRASE_2000)
                        await receive(
                            teacher, "translation_preview", seq=1, lang="en",
                            text=f"[en] {PHRASE_2000}", untranslated=False,
                        )
                        await receive(student, "caption", seq=1, ja=PHRASE_2000)
                    for ws in (teacher, student):
                        with pytest.raises(websockets.ConnectionClosed) as closed:
                            await asyncio.wait_for(ws.recv(), timeout=2)
                        assert closed.value.rcvd.code == 1012
                    if expires:
                        assert not any(task.get_name() == "recording-finalizer"
                                       for task in asyncio.all_tasks())
                finally:
                    if expires:
                        asr.gate.release.set()
            yield running

    monkeypatch.setattr("server.serving.start_listeners", loopback_listeners)
    event_loop.run(main._serve(app, open_browser=False))
    if expires:
        assert list(tmp_path.iterdir()) == []
        return
    (saved,) = tmp_path.glob("*/transcript.jsonl")
    (entry,) = transcript(saved)
    assert entry["ja"] == PHRASE_2000
    assert entry["translations"]["en"]["text"] == f"[en] {PHRASE_2000}"


def test_save_failure_keeps_teacher_connected_and_end_retries(tmp_path, caplog):
    destination = tmp_path / "recordings"
    destination.touch()
    app = make_app(destination, default_on=True)

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as teacher, client.websocket_connect("/ws") as student:
            join_student(student, "en")
            join_teacher(teacher)
            start_session(teacher)
            wait_for(student, SessionStateMsg, state="live")
            send_utterance(teacher, key=2000)
            wait_for(student, Caption)

            teacher.send_json({"type": "control", "action": "end"})
            wait_for(student, SessionStateMsg, state="ended")
            assert wait_for(teacher, ErrorMsg).code == "recording_save_failed"
            assert any(
                record.exc_info and isinstance(record.exc_info[1], FileExistsError)
                for record in caplog.records
            )

            teacher.send_json({"type": "control", "action": "start"})
            assert wait_for(teacher, ErrorMsg).code == "recording_save_failed"
            assert destination.is_file()

            destination.unlink()
            teacher.send_json({"type": "control", "action": "end"})
            set_recording(teacher, False)
            received = []
            wait_for(student, RecordingState, on=False, received=received)
            assert [msg.state for msg in received if isinstance(msg, SessionStateMsg)] == ["ended"]

            (transcript,) = destination.glob("*/transcript.jsonl")
            (line,) = transcript.read_text(encoding="utf-8").splitlines()
            assert json.loads(line)["ja"] == PHRASE_2000

            start_session(teacher)
            wait_for(student, SessionStateMsg, state="live")


class TestRecordingFiles:
    def test_appends_jsonl_during_lesson_and_writes_markdown_at_end(self, tmp_path):
        app = make_app(tmp_path)
        with TestClient(app) as client:
            with client.websocket_connect("/ws") as teacher, client.websocket_connect("/ws") as student:
                join_student(student, "en")
                join_teacher(teacher)
                set_recording(teacher, True)
                wait_for(teacher, RecordingState, on=True)
                wait_for(student, RecordingState, on=True)
                start_session(teacher)
                wait_for(student, SessionStateMsg, state="live")
                send_utterance(teacher, key=2000)
                wait_for(student, Caption)
                # 授業中は逐次 JSONL のみ追記され、Markdown はまだ生成されない
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    jsonl_files = list(tmp_path.glob("*/transcript.jsonl"))
                    if jsonl_files and any(
                        "en" in entry["translations"] for entry in transcript(jsonl_files[0])
                    ):
                        break
                    time.sleep(0.01)
                (live_jsonl,) = tmp_path.glob("*/transcript.jsonl")
                live_entries = transcript(live_jsonl)
                assert any(
                    entry["ja"] == PHRASE_2000
                    and entry["translations"].get("en", {}).get("text") == f"[en] {PHRASE_2000}"
                    for entry in live_entries
                )
                assert not live_jsonl.with_name("transcript.ja.md").exists()
                assert not live_jsonl.with_name("transcript.en.md").exists()
                teacher.send_json({"type": "control", "action": "end"})
                wait_for(student, SessionStateMsg, state="ended")

        # 終了後、重複解消された JSONL と言語別 Markdown が同じフォルダへ保存されている
        dirs = list(tmp_path.iterdir())
        assert len(dirs) == 1
        out = dirs[0]
        assert out == live_jsonl.parent
        assert (out / "transcript.jsonl").exists()
        assert (out / "transcript.ja.md").exists()
        assert (out / "transcript.en.md").exists()
        assert not (out / "transcript.zh.md").exists()  # zh選択者0名 → 訳文なし

        rows = (out / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(rows) == 1
        entry = json.loads(rows[0])
        assert entry["ja"] == PHRASE_2000
        assert entry["translations"]["en"]["text"] == f"[en] {PHRASE_2000}"

    def test_output_contains_no_student_info(self, tmp_path):
        app = make_app(tmp_path)
        with TestClient(app) as client:
            with client.websocket_connect("/ws") as teacher, client.websocket_connect("/ws") as student:
                join_student(student, "en")
                join_teacher(teacher)
                set_recording(teacher, True)
                wait_for(teacher, RecordingState, on=True)
                wait_for(student, RecordingState, on=True)
                start_session(teacher)
                wait_for(student, SessionStateMsg, state="live")
                send_utterance(teacher, key=2000)
                wait_for(student, Caption)
                teacher.send_json({"type": "control", "action": "end"})
                wait_for(student, SessionStateMsg, state="ended")

        out = list(tmp_path.iterdir())[0]
        entry = json.loads((out / "transcript.jsonl").read_text(encoding="utf-8").splitlines()[0])
        # 発話由来のキーのみ（接続元・クライアントID等が無い）
        assert set(entry.keys()) == {
            "seq", "created_at", "t_start", "t_end", "ja", "asr_ms", "translations"
        }

    def test_live_jsonl_survives_abrupt_crash_without_end(self, tmp_path):
        from server.recorder import load_jsonl_entries

        app = make_app(tmp_path, default_on=True)
        with TestClient(app) as client:
            with client.websocket_connect("/ws") as teacher, client.websocket_connect("/ws") as student:
                join_student(student, "en")
                join_teacher(teacher)
                start_session(teacher)
                wait_for(student, SessionStateMsg, state="live")
                send_utterance(teacher, key=1000)
                wait_for(student, Caption, seq=1)
                send_utterance(teacher, key=2000)
                wait_for(student, Caption, seq=2)

                # end を送らずにディスク上の逐次 JSONL を直接確認する（途中強制終了の再現）
                deadline = time.monotonic() + 2
                recovered = []
                while time.monotonic() < deadline:
                    files = list(tmp_path.glob("*/transcript.jsonl"))
                    if files:
                        recovered = load_jsonl_entries(files[0])
                        if len(recovered) == 2 and all("en" in e["translations"] for e in recovered):
                            break
                    time.sleep(0.01)

                assert [e["ja"] for e in recovered] == [PHRASE_1000, PHRASE_2000]
                assert [e["translations"]["en"]["text"] for e in recovered] == [
                    f"[en] {PHRASE_1000}",
                    f"[en] {PHRASE_2000}",
                ]
                for entry in recovered:
                    assert set(entry.keys()) == {
                        "seq", "created_at", "t_start", "t_end", "ja", "asr_ms", "translations"
                    }
                    assert set(entry["translations"]["en"].keys()) == {"text", "engine", "mt_ms"}


def test_recording_write_runs_off_event_loop_without_blocking_websocket(tmp_path, monkeypatch):
    from server.recorder import SessionRecorder

    entered = threading.Event()
    release = threading.Event()
    worker_threads: list[str] = []
    original_write = SessionRecorder.write

    def slow_write(self, *, final=True):
        worker_threads.append(threading.current_thread().name)
        entered.set()
        if not release.wait(5):
            raise TimeoutError("slow_write gate was not released")
        return original_write(self, final=final)

    monkeypatch.setattr(SessionRecorder, "write", slow_write)
    app = make_app(tmp_path, default_on=True, recording_wait_s=5)
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as teacher, client.websocket_connect("/ws") as student:
            join_student(student, "en")
            join_teacher(teacher)
            start_session(teacher)
            wait_for(student, SessionStateMsg, state="live")
            send_utterance(teacher, key=1000)
            wait_for(student, Caption, seq=1)

            try:
                teacher.send_json({"type": "control", "action": "end"})
                wait_for(student, SessionStateMsg, state="ended")
                assert entered.wait(2)
                # ディスク書き出しがワーカースレッドで停止中でも、新規 WS 接続が応答できること
                with client.websocket_connect("/ws") as observer:
                    joined = join_student(observer, "en")
                    assert joined.session_state == "ended"
            finally:
                release.set()

    assert worker_threads and all(name.startswith("recording") for name in worker_threads)
    (saved,) = tmp_path.glob("*/transcript.jsonl")
    assert [entry["ja"] for entry in transcript(saved)] == [PHRASE_1000]


def test_lesson_end_recording_does_not_wait_for_student_reconnect_replay(tmp_path):
    class GatedReplayMT(FakeTranslationEngine):
        def __init__(self):
            super().__init__(["en", "zh"])
            self.gate = InferenceGate()

        def translate(self, text, target_lang):
            if target_lang == "zh":
                self.gate.hold()
            return super().translate(text, target_lang)

    mt = GatedReplayMT()
    app = make_app(tmp_path, default_on=True, mt=mt, recording_wait_s=30)
    with TestClient(app) as client:
        with (
            client.websocket_connect("/ws") as teacher,
            client.websocket_connect("/ws") as student_en,
            client.websocket_connect("/ws") as student_zh,
        ):
            join_student(student_en, "en")
            join_teacher(teacher)
            start_session(teacher)
            wait_for(student_en, SessionStateMsg, state="live")
            send_utterance(teacher, key=1000)
            wait_for(student_en, Caption, seq=1)

            try:
                # 別の生徒が zh で再接続し、復元キューの翻訳がゲートで停止している状態を作る
                join_student(student_zh, "zh", last_seq=0)
                assert mt.gate.entered.wait(2)

                # 再接続復元が完了していなくても、授業終了の記録保存が待たされず完了すること
                teacher.send_json({"type": "control", "action": "end"})
                set_recording(teacher, False)
                received = []
                wait_for(teacher, RecordingState, on=False, received=received)
                assert not any(
                    isinstance(msg, ErrorMsg) and msg.code == "recording_pending"
                    for msg in received
                )

                (saved,) = tmp_path.glob("*/transcript.jsonl")
                assert [entry["ja"] for entry in transcript(saved)] == [PHRASE_1000]
                assert transcript(saved)[0]["translations"]["en"]["text"] == f"[en] {PHRASE_1000}"
                assert saved.with_name("transcript.ja.md").exists()
                assert saved.with_name("transcript.en.md").exists()
            finally:
                mt.gate.release.set()
