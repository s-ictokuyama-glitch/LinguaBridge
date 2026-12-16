"""Issue #274: 実サブプロセス（ProcessInferenceRunner）でのアイドルメモリ解放・自動再準備・3言語配信の統合テスト。"""

from __future__ import annotations

import os
import time

import psutil

from server import ws_protocol as proto
from server.config import Language
from server.inference_process import ProcessInferenceRunner
from server.main import create_app
from server.publication import Publication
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


def _child_pid(runner: ProcessInferenceRunner) -> int | None:
    generation = runner._generation
    if generation is None or generation.cleanup is not None:
        return None
    try:
        pid = generation.process.pid
    except ValueError:
        return None
    return pid if (pid is not None and generation.process.is_alive()) else None


def _wait_until(predicate, *, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met within timeout")


def test_idle_unload_releases_subprocess_rss_and_reprepares_for_next_3lang_lesson():
    config = make_ws_test_config()
    config.asr.engine = "fake"
    config.mt.engine = "fake"
    config.limits.idle_unload_s = 0.25
    config.languages = [
        Language(code="en", label="English"),
        Language(code="zh", label="中文（简体）"),
        Language(code="ko", label="한국어"),
    ]
    # Do NOT inject engines so create_app wraps BOTH ASR and MT in real ProcessInferenceRunner subprocesses
    app = create_app(
        config,
        Publication(config.server),
        join_code=JOIN_CODE,
        teacher_code=TEACHER_CODE,
    )
    asr_runner = app.state.pipeline._asr_runner
    mt_runner = app.state.pipeline.captions._mt_runner
    assert isinstance(asr_runner, ProcessInferenceRunner)
    assert isinstance(mt_runner, ProcessInferenceRunner)

    with (
        TestClient(app) as client,
        client.websocket_connect("/ws") as teacher,
        client.websocket_connect("/ws") as student_en,
        client.websocket_connect("/ws") as student_zh,
        client.websocket_connect("/ws") as student_ko,
    ):
        _wait_until(lambda: app.state.pipeline.ready, timeout_s=10.0)
        asr_pid_1 = _child_pid(asr_runner)
        mt_pid_1 = _child_pid(mt_runner)
        assert asr_pid_1 is not None and asr_pid_1 != os.getpid()
        assert mt_pid_1 is not None and mt_pid_1 != os.getpid()
        assert psutil.Process(asr_pid_1).memory_info().rss > 0
        assert psutil.Process(mt_pid_1).memory_info().rss > 0

        join_teacher(teacher)
        join_student(student_en, "en")
        join_student(student_zh, "zh")
        join_student(student_ko, "ko")

        # Period 1: live captions across 3 languages
        start_session(teacher)
        for sock in (student_en, student_zh, student_ko):
            wait_for(sock, proto.SessionStateMsg, state="live")

        send_utterance(teacher, key=1000)
        assert wait_for(student_en, proto.Caption).text == f"[en] {PHRASE_1000}"
        assert wait_for(student_zh, proto.Caption).text == f"[zh] {PHRASE_1000}"
        assert wait_for(student_ko, proto.Caption).text == f"[ko] {PHRASE_1000}"

        # End Period 1 -> after idle_unload_s, BOTH child processes exit and release RSS
        teacher.send_json({"type": "control", "action": "end"})
        wait_for(teacher, proto.SessionStateMsg, state="ended")
        for sock in (student_en, student_zh, student_ko):
            wait_for(sock, proto.SessionStateMsg, state="ended")

        _wait_until(
            lambda: (
                not asr_runner.has_live_process
                and not mt_runner.has_live_process
                and not psutil.pid_exists(asr_pid_1)
                and not psutil.pid_exists(mt_pid_1)
            ),
            timeout_s=10.0,
        )

        # Period 2: start automatically re-prepares unloaded runners (repreparing -> ready)
        teacher.send_json({"type": "control", "action": "start"})
        wait_for(teacher, proto.SessionStateMsg, state="live")
        for sock in (student_en, student_zh, student_ko):
            wait_for(sock, proto.SessionStateMsg, state="live")

        assert wait_for(teacher, proto.InferenceStatus, state="repreparing").state == "repreparing"
        assert wait_for(teacher, proto.InferenceStatus, state="ready").state == "ready"
        for sock in (student_en, student_zh, student_ko):
            assert wait_for(sock, proto.InferenceStatus, state="repreparing").state == "repreparing"
            assert wait_for(sock, proto.InferenceStatus, state="ready").state == "ready"

        asr_pid_2 = _child_pid(asr_runner)
        mt_pid_2 = _child_pid(mt_runner)
        assert asr_pid_2 is not None and asr_pid_2 != asr_pid_1
        assert mt_pid_2 is not None and mt_pid_2 != mt_pid_1
        assert psutil.Process(asr_pid_2).memory_info().rss > 0
        assert psutil.Process(mt_pid_2).memory_info().rss > 0

        # Deliver live captions in Period 2 across all 3 languages
        send_utterance(teacher, key=2000)
        cap_en = wait_for(student_en, proto.Caption)
        cap_zh = wait_for(student_zh, proto.Caption)
        cap_ko = wait_for(student_ko, proto.Caption)
        assert (cap_en.seq, cap_en.text) == (1, f"[en] {PHRASE_2000}")
        assert (cap_zh.seq, cap_zh.text) == (1, f"[zh] {PHRASE_2000}")
        assert (cap_ko.seq, cap_ko.text) == (1, f"[ko] {PHRASE_2000}")

    # After app shutdown, all inference subprocesses are reaped
    assert not psutil.pid_exists(asr_pid_2)
    assert not psutil.pid_exists(mt_pid_2)


def test_restarting_before_idle_unload_deadline_cancels_timer_and_keeps_processes():
    config = make_ws_test_config()
    config.asr.engine = "fake"
    config.mt.engine = "fake"
    config.limits.idle_unload_s = 1.0
    app = create_app(
        config,
        Publication(config.server),
        join_code=JOIN_CODE,
        teacher_code=TEACHER_CODE,
    )
    asr_runner = app.state.pipeline._asr_runner
    mt_runner = app.state.pipeline.captions._mt_runner
    assert isinstance(asr_runner, ProcessInferenceRunner)
    assert isinstance(mt_runner, ProcessInferenceRunner)

    with (
        TestClient(app) as client,
        client.websocket_connect("/ws") as teacher,
        client.websocket_connect("/ws") as student_en,
    ):
        _wait_until(lambda: app.state.pipeline.ready, timeout_s=10.0)
        asr_pid = _child_pid(asr_runner)
        mt_pid = _child_pid(mt_runner)
        assert asr_pid is not None and mt_pid is not None

        join_teacher(teacher)
        join_student(student_en, "en")
        start_session(teacher)
        wait_for(student_en, proto.SessionStateMsg, state="live")

        teacher.send_json({"type": "control", "action": "end"})
        wait_for(teacher, proto.SessionStateMsg, state="ended")
        time.sleep(0.1)

        # Restart well before idle_unload_s (1.0s) expires -> timer must be cancelled
        teacher.send_json({"type": "control", "action": "start"})
        wait_for(teacher, proto.SessionStateMsg, state="live")
        time.sleep(1.15)

        # Same child processes remain alive
        assert _child_pid(asr_runner) == asr_pid
        assert _child_pid(mt_runner) == mt_pid
        assert psutil.pid_exists(asr_pid) and psutil.pid_exists(mt_pid)
