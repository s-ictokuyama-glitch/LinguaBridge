from threading import Event

import pytest
from starlette.websockets import WebSocketDisconnect

from server.asr.fake_engine import FakeASREngine
from server.main import create_app
from server.mt.fake_engine import FakeTranslationEngine
from server.publication import Publication
from server.ws_protocol import AsrFinal, Caption, ErrorMsg, Stats
from tests.helpers import (
    JOIN_CODE,
    PHRASE_1000,
    PHRASE_3000,
    TEACHER_CODE,
    TestClient,
    join_student,
    join_teacher,
    make_ws_test_config,
    send_utterance,
    start_session,
    wait_for,
)


def make_app(mt, *, capacity=8, watermark=1):
    config = make_ws_test_config()
    config.limits.mt_queue_max = capacity
    config.limits.mt_replay_watermark = watermark
    config.monitoring.stats_interval_s = 0.05
    return create_app(
        config, Publication(config.server), asr_engine=FakeASREngine(),
        mt_engine=mt, join_code=JOIN_CODE, teacher_code=TEACHER_CODE,
    )


def test_reconnect_can_retry_after_replay_admission_fails():
    gate = Event()
    app = make_app(FakeTranslationEngine(gate=gate))
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws") as teacher,
        client.websocket_connect("/ws") as observer,
    ):
        join_teacher(teacher)
        join_student(observer, "zh")
        start_session(teacher)
        try:
            for key in (1000, 2000):
                send_utterance(teacher, key)
            wait_for(teacher, Stats, mt_calls=1, mt_queue_depth=1)
            with client.websocket_connect("/ws") as student:
                join_student(student, "en", last_seq=0)
                with pytest.raises(WebSocketDisconnect) as closed:
                    student.receive_text()
                assert closed.value.code == 1013
        finally:
            gate.set()
        assert [wait_for(observer, Caption).seq for _ in range(2)] == [1, 2]

        with client.websocket_connect("/ws") as student:
            gate.clear()
            try:
                join_student(student, "en", last_seq=0)
                wait_for(teacher, Stats, mt_calls=3)
                send_utterance(teacher, 3000)
                wait_for(teacher, Stats, mt_queue_depth=2)
            finally:
                gate.set()
            assert [wait_for(student, Caption).seq for _ in range(3)] == [1, 3, 2]
            assert wait_for(observer, Caption).seq == 3


def test_full_live_queue_delivers_every_confirmed_caption():
    started = Event()
    release = Event()

    class HeldTranslation(FakeTranslationEngine):
        def translate(self, text_ja, target_lang):
            started.set()
            assert release.wait(5)
            return super().translate(text_ja, target_lang)

    app = make_app(HeldTranslation(), capacity=1)
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws") as teacher,
        client.websocket_connect("/ws") as student,
    ):
        join_teacher(teacher)
        join_student(student, "en")
        start_session(teacher)
        try:
            send_utterance(teacher, 1000)
            assert started.wait(3)
            send_utterance(teacher, 2000)
            send_utterance(teacher, 3000)
            wait_for(teacher, ErrorMsg, code="mt_backlog")
        finally:
            release.set()
        assert [wait_for(student, Caption).seq for _ in range(3)] == [1, 2, 3]


def test_two_reconnecting_students_share_replay_turns():
    gate = Event()
    mt = FakeTranslationEngine(gate=gate)
    app = make_app(mt, watermark=2)
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws") as teacher,
        client.websocket_connect("/ws") as first,
        client.websocket_connect("/ws") as second,
    ):
        join_teacher(teacher)
        start_session(teacher)
        for seq, key in enumerate((1000, 2000, 3000), 1):
            send_utterance(teacher, key)
            wait_for(teacher, AsrFinal, seq=seq)
        try:
            join_student(first, "en", last_seq=0)
            wait_for(teacher, Stats, mt_calls=1, mt_queue_depth=0, queue_depth=0, overloaded=False)
            join_student(second, "zh", last_seq=0)
        finally:
            gate.set()
        for socket in (first, second):
            assert [wait_for(socket, Caption).seq for _ in range(3)] == [1, 2, 3]
        assert mt.calls.index((PHRASE_1000, "zh")) < mt.calls.index((PHRASE_3000, "en"))
