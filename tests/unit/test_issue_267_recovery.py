"""Issue #267: 推論再起動の連鎖タイムアウト防止・再準備表示・日本語原文フォールバック・時限別履歴リセット。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from functools import partial
from pathlib import Path

import pytest

from server.asr import haas_onnx_engine as haas_mod
from server.asr.base import ASRResult
from server.asr.fake_engine import FakeASREngine
from server.inference import InferenceFailed, InferenceSucceeded, InferenceTimedOut
from server.inference_process import ProcessInferenceRunner
from server.main import _open_teacher_page_when_ready, create_app
from server.mt.fake_engine import FakeTranslationEngine
from server.pipeline import Pipeline
from server.publication import Publication
from server.roster import Roster
from server.ws_protocol import Caption, InferenceStatus, Joined, SessionStateMsg
from tests.helpers import (
    JOIN_CODE,
    PHRASE_1000,
    PHRASE_2000,
    TEACHER_CODE,
    TestClient,
    join_student,
    join_teacher,
    make_ws_test_config,
    send_utterance,
    start_session,
    wait_for,
)


class _SlowRestartEngine:
    """初回は即起動、2回目（再起動後）は slow_reload_s だけ warmup に時間がかかるエンジン。"""

    def __init__(self, directory: Path, *, slow_reload_s: float = 0.6) -> None:
        self.directory = Path(directory)
        self.slow_reload_s = slow_reload_s

    def warmup(self) -> None:
        marker = self.directory / "boot_count"
        count = int(marker.read_text()) + 1 if marker.exists() else 1
        marker.write_text(str(count))
        if count >= 2:
            time.sleep(self.slow_reload_s)

    def translate(self, text: str, lang: str) -> str:
        if text == "crash-now":
            os._exit(23)
        if text == "hang-now":
            time.sleep(5.0)
        return f"[{lang}] {text}"


def test_parallel_asr_and_mt_warmup():
    asr_entered = threading.Event()
    mt_entered = threading.Event()
    both_entered = threading.Event()

    class BarrierASR(FakeASREngine):
        def warmup(self) -> None:
            asr_entered.set()
            assert mt_entered.wait(2.0), "MT warmup did not run concurrently with ASR warmup"
            both_entered.set()

    class BarrierMT(FakeTranslationEngine):
        def warmup(self) -> None:
            mt_entered.set()
            assert asr_entered.wait(2.0), "ASR warmup did not run concurrently with MT warmup"
            both_entered.set()

    async def scenario() -> None:
        config = make_ws_test_config()
        pipeline = Pipeline(Roster(config.limits), config, BarrierASR(), BarrierMT(["en", "zh"]))
        await pipeline.start()
        try:
            assert pipeline._warmup_task is not None
            await asyncio.wait_for(pipeline._warmup_task, timeout=3.0)
            assert both_entered.is_set()
            assert pipeline.ready is True
        finally:
            await pipeline.stop()

    asyncio.run(scenario())


def test_haas_model_hash_verification_is_cached_and_detects_tampering(tmp_path, monkeypatch):
    files = {
        "encoder_int8.onnx": b"encoder-bytes",
        "encoder_int8.onnx.data": b"weights-bytes-0123456789",
        "decoder.onnx": b"decoder-bytes",
        "joiner.onnx": b"joiner-bytes",
        "tokens.txt": b"<blk> 0\n",
    }
    manifest_files = {}
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)
        manifest_files[name] = {
            "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    manifest_bytes = json.dumps(
        {
            "formats": {"int8": {"encoder": "encoder_int8.onnx"}},
            "common": {"decoder": "decoder.onnx", "joiner": "joiner.onnx", "tokens": "tokens.txt"},
            "files": manifest_files,
        }
    ).encode("utf-8")
    (tmp_path / "manifest.json").write_bytes(manifest_bytes)
    monkeypatch.setattr(haas_mod, "MANIFEST_SHA256", hashlib.sha256(manifest_bytes).hexdigest())
    monkeypatch.setattr(haas_mod, "_VERIFIED_CACHE", {})

    digest_calls = 0
    real_file_digest = hashlib.file_digest

    def counting_digest(*args, **kwargs):
        nonlocal digest_calls
        digest_calls += 1
        return real_file_digest(*args, **kwargs)

    monkeypatch.setattr(hashlib, "file_digest", counting_digest)

    snapshot = haas_mod.verify_and_snapshot(tmp_path, "int8")
    assert digest_calls == len(files)

    # Cached call + snapshot reuse must NOT re-hash all files
    digest_calls = 0
    paths = haas_mod.verified_model_paths(tmp_path, "int8", verified_snapshot=snapshot)
    assert paths["encoder"] == tmp_path / "encoder_int8.onnx"
    assert digest_calls == 0

    # Tampering invalidates cache/snapshot and fails SHA256 verification
    tampered = tmp_path / "encoder_int8.onnx.data"
    tampered.write_bytes(b"TAMPERED-data-0123456789")
    with pytest.raises(ValueError, match="SHA256"):
        haas_mod.verified_model_paths(tmp_path, "int8", verified_snapshot=snapshot)


@pytest.mark.parametrize("trigger", ["crash-now", "hang-now"])
def test_restart_after_crash_or_timeout_excludes_reload_from_next_budget_and_reports_repreparing(
    tmp_path, trigger
):
    async def scenario() -> None:
        states: list[bool] = []
        factory = partial(_SlowRestartEngine, tmp_path, slow_reload_s=0.6)
        engine = factory()
        runner = ProcessInferenceRunner(
            engine, factory, startup_timeout_s=5.0, name="mt", on_state_change=states.append
        )
        try:
            assert isinstance(await runner.run(engine.warmup, timeout=5.0), InferenceSucceeded)
            assert states == []

            first = await runner.run(partial(engine.translate, trigger, "en"), timeout=0.25)
            assert isinstance(first, InferenceFailed if trigger == "crash-now" else InferenceTimedOut)

            # Request timeout (0.35s) is SHORTER than reload time (0.6s).
            # Because reload is excluded from request budget, next utterance MUST succeed!
            second = await runner.run(partial(engine.translate, "recovered", "en"), timeout=0.35)
            assert isinstance(second, InferenceSucceeded), second
            assert second.value == "[en] recovered"
            assert states == [True, False]
            assert runner.repreparing is False
        finally:
            await runner.aclose()

    asyncio.run(scenario())


def test_open_teacher_page_waits_for_configured_startup_timeout(monkeypatch):
    opened: list[str] = []

    class DummyPipeline:
        def __init__(self) -> None:
            self.checks = 0
            self.ready = False

    pipeline = DummyPipeline()

    async def fake_sleep(_delay: float) -> None:
        pipeline.checks += 1
        if pipeline.checks == 3:
            pipeline.ready = True

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr("webbrowser.open", opened.append)

    asyncio.run(_open_teacher_page_when_ready(pipeline, "http://127.0.0.1:8000/teacher", timeout_s=0.5))
    assert opened == ["http://127.0.0.1:8000/teacher"]


def test_repreparing_status_visible_in_ready_healthz_and_ws():
    config = make_ws_test_config()
    app = create_app(
        config,
        Publication(config.server),
        asr_engine=FakeASREngine(),
        mt_engine=FakeTranslationEngine(["en", "zh"]),
        join_code=JOIN_CODE,
        teacher_code=TEACHER_CODE,
    )
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws") as teacher,
        client.websocket_connect("/ws") as student,
    ):
        join_teacher(teacher)
        join_student(student, "en")
        assert client.get("/ready").status_code == 200
        assert client.get("/healthz").json()["repreparing"] is False

        # Trigger repreparing transition on pipeline via runner state
        mt_runner = app.state.pipeline.captions._mt_runner
        setattr(mt_runner, "_test_repreparing", True)
        orig_prop = type(mt_runner).repreparing
        try:
            type(mt_runner).repreparing = property(lambda self: bool(getattr(self, "_test_repreparing", False)))
            app.state.pipeline._on_runner_state_change(True)
            assert client.get("/ready").status_code == 503
            assert client.get("/ready").json() == {"status": "repreparing"}
            assert client.get("/healthz").json()["repreparing"] is True
            assert wait_for(teacher, InferenceStatus).state == "repreparing"
            assert wait_for(student, InferenceStatus).state == "repreparing"

            # New join while repreparing sees inference_state="repreparing" in Joined
            with client.websocket_connect("/ws") as late_student:
                late_student.send_json({"type": "join", "role": "student", "code": JOIN_CODE, "lang": "en"})
                joined = wait_for(late_student, Joined)
                assert joined.inference_state == "repreparing"

            setattr(mt_runner, "_test_repreparing", False)
            app.state.pipeline._on_runner_state_change(False)
            assert client.get("/ready").status_code == 200
            assert client.get("/healthz").json()["repreparing"] is False
            assert wait_for(teacher, InferenceStatus).state == "ready"
            assert wait_for(student, InferenceStatus).state == "ready"
        finally:
            type(mt_runner).repreparing = orig_prop


def test_mt_failure_delivers_japanese_original_fallback_without_poisoning_cache():
    class FlakyMT(FakeTranslationEngine):
        def __init__(self) -> None:
            super().__init__(["en", "zh"])
            self.fail_once = True

        def translate(self, text_ja: str, target_lang: str) -> str:
            if self.fail_once and target_lang == "en":
                self.fail_once = False
                raise RuntimeError("injected mt crash")
            return super().translate(text_ja, target_lang)

    config = make_ws_test_config()
    mt = FlakyMT()
    app = create_app(
        config,
        Publication(config.server),
        asr_engine=FakeASREngine(),
        mt_engine=mt,
        join_code=JOIN_CODE,
        teacher_code=TEACHER_CODE,
    )
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws") as teacher,
        client.websocket_connect("/ws") as student,
    ):
        join_teacher(teacher)
        join_student(student, "en")
        start_session(teacher)
        send_utterance(teacher, key=1000)

        fallback = wait_for(student, Caption)
        assert fallback.seq == 1
        assert fallback.ja == PHRASE_1000
        assert fallback.text == PHRASE_1000
        assert fallback.untranslated is True

        # Failed translation must NOT be cached or stored in utterance.translations
        assert app.state.pipeline.captions.metrics().cache.size == 0
        assert "en" not in app.state.pipeline.captions.history.since(0)[0].translations

        # Second identical utterance translates normally after MT recovers
        send_utterance(teacher, key=1000)
        recovered = wait_for(student, Caption)
        assert recovered.seq == 2
        assert recovered.text == f"[en] {PHRASE_1000}"
        assert recovered.untranslated is False


def test_end_to_start_rotates_lesson_id_and_clears_history_and_cache():
    config = make_ws_test_config()
    app = create_app(
        config,
        Publication(config.server),
        asr_engine=FakeASREngine(),
        mt_engine=FakeTranslationEngine(["en", "zh"]),
        join_code=JOIN_CODE,
        teacher_code=TEACHER_CODE,
    )
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws") as teacher,
        client.websocket_connect("/ws") as student,
    ):
        teacher_joined = join_teacher(teacher)
        student_joined = join_student(student, "en")
        lesson1_id = teacher_joined.lesson_id
        assert lesson1_id
        assert student_joined.lesson_id == lesson1_id

        start_session(teacher)
        send_utterance(teacher, key=1000)
        cap1 = wait_for(student, Caption)
        assert (cap1.seq, cap1.text) == (1, f"[en] {PHRASE_1000}")
        assert app.state.pipeline.captions.metrics().cache.size == 1

        # End Period 1, then Start Period 2
        teacher.send_json({"type": "control", "action": "end"})
        end_msg = wait_for(student, SessionStateMsg, state="ended")
        assert end_msg.lesson_id == lesson1_id

        teacher.send_json({"type": "control", "action": "start"})
        live_msg = wait_for(student, SessionStateMsg, state="live")
        lesson2_id = live_msg.lesson_id
        assert lesson2_id and lesson2_id != lesson1_id
        assert app.state.pipeline.captions.history.seq_head == 0
        assert app.state.pipeline.captions.metrics().cache.size == 0

        # Period 2 utterance starts at seq=1 and does not leak Period 1 history on reconnect or set_lang
        send_utterance(teacher, key=2000)
        cap2 = wait_for(student, Caption)
        assert (cap2.seq, cap2.text) == (1, f"[en] {PHRASE_2000}")

        with client.websocket_connect("/ws") as reconnected:
            reconnected_joined = join_student(reconnected, "zh", last_seq=0)
            assert reconnected_joined.lesson_id == lesson2_id
            assert reconnected_joined.seq_head == 1
            replayed = wait_for(reconnected, Caption)
            assert (replayed.seq, replayed.text) == (1, f"[zh] {PHRASE_2000}")

        # Bug 1 regression: student disconnected mid-Period-1 at last_seq=1 (or higher)
        # reconnects after Period 2 starts with old lesson_id -> receives Period 2 from seq=1
        with client.websocket_connect("/ws") as stale_reconn:
            stale_reconn.send_json({
                "type": "join", "role": "student", "code": JOIN_CODE,
                "lang": "en", "last_seq": 1, "lesson_id": lesson1_id,
            })
            joined_p2 = wait_for(stale_reconn, Joined)
            assert joined_p2.lesson_id == lesson2_id
            replayed_p2 = wait_for(stale_reconn, Caption)
            assert (replayed_p2.seq, replayed_p2.text) == (1, f"[en] {PHRASE_2000}")


def test_inflight_period1_replay_does_not_leak_into_period2():
    """Bug 2 regression: an in-flight Period-1 replay translation finishing after end->start must be dropped."""
    entered = threading.Event()
    release = threading.Event()

    class GatedReplayMT(FakeTranslationEngine):
        def translate(self, text_ja: str, target_lang: str) -> str:
            if text_ja == PHRASE_1000 and target_lang == "zh":
                entered.set()
                assert release.wait(5.0)
            return super().translate(text_ja, target_lang)

    config = make_ws_test_config()
    app = create_app(
        config,
        Publication(config.server),
        asr_engine=FakeASREngine(),
        mt_engine=GatedReplayMT(["en", "zh"]),
        join_code=JOIN_CODE,
        teacher_code=TEACHER_CODE,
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
        assert wait_for(student_en, Caption).seq == 1

        # End Period 1 cleanly
        teacher.send_json({"type": "control", "action": "end"})
        wait_for(student_en, SessionStateMsg, state="ended")

        # While ended, a Chinese student reconnects with last_seq=0 -> starts replay MT for Period 1 seq=1
        with client.websocket_connect("/ws") as student_zh:
            student_zh.send_json({"type": "join", "role": "student", "code": JOIN_CODE, "lang": "zh", "last_seq": 0})
            wait_for(student_zh, Joined)
            try:
                assert entered.wait(3.0)
                # Start Period 2 while Period-1 replay translation is still in-flight!
                teacher.send_json({"type": "control", "action": "start"})
                wait_for(student_zh, SessionStateMsg, state="live")
            finally:
                release.set()

            # Period 2 utterance -> student_zh MUST receive Period 2's seq=1, NOT Period 1's stale replay!
            send_utterance(teacher, key=2000)
            cap = wait_for(student_zh, Caption)
            assert (cap.seq, cap.ja, cap.text) == (1, PHRASE_2000, f"[zh] {PHRASE_2000}")
            # Period 1 translation must NOT have been re-inserted into Period 2's cache
            assert app.state.pipeline.captions.metrics().cache.size == 2  # en + zh of PHRASE_2000 only


def test_issue_267_frontend_node_suite():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js が必要")
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [node, "--test", "tests/issue_267_ui.cjs"],
        cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
