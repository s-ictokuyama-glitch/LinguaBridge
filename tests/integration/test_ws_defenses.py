"""WSの防御（#25 A-4 / whisper-flow W-4）。

Origin 検証・受信サイズ上限・生徒数上限。いずれも
「断るべきものを断る」と「断ってはいけないものを通す」の両方を主張する。
LAN内の正規の使い方（ブラウザ・replay_client）が巻き添えで落ちないことが要点。
"""

from __future__ import annotations

import pytest
from starlette.websockets import WebSocketDisconnect

from server import ws_protocol as proto
from server.publication import Publication
from server.asr.fake_engine import FakeASREngine
from server.main import create_app, origin_allowed
from server.mt.fake_engine import FakeTranslationEngine
from tests.helpers import (
    JOIN_CODE,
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


def make_app(**limit_overrides):
    config = make_ws_test_config()
    for key, value in limit_overrides.items():
        setattr(config.limits, key, value)
    return create_app(
        config, Publication(config.server),
        asr_engine=FakeASREngine(),
        mt_engine=FakeTranslationEngine(["en", "zh"]),
        join_code=JOIN_CODE, teacher_code=TEACHER_CODE,
    )


class TestOriginRule:
    @pytest.mark.parametrize(
        "origin, host",
        [
            (None, "192.168.1.34:8000"),  # 非ブラウザ（replay_client 等）
            ("http://192.168.1.34:8000", "192.168.1.34:8000"),  # 生徒ページ
            ("https://192.168.1.34:8443", "192.168.1.34:8443"),  # 先生ページ
            ("http://localhost:8000", "localhost:8000"),
        ],
    )
    def test_same_host_and_headerless_clients_are_allowed(self, origin, host):
        assert origin_allowed(origin, host, []) is True

    @pytest.mark.parametrize(
        "origin",
        [
            "https://evil.example.com",
            "http://192.168.1.99:8000",  # LAN内の別ホストに置かれたページ
            "null",  # file:// / サンドボックス
        ],
    )
    def test_other_hosts_are_rejected(self, origin):
        assert origin_allowed(origin, "192.168.1.34:8000", []) is False

    def test_explicit_allow_list_wins(self):
        allowed = ["https://kiosk.school.local"]
        assert origin_allowed("https://kiosk.school.local", "192.168.1.34:8000", allowed) is True

    def test_rejected_origin_cannot_open_the_socket(self):
        with TestClient(make_app()) as client:
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(
                    "/ws", headers={"origin": "https://evil.example.com"}
                ) as ws:
                    ws.receive_text()

    def test_same_origin_browser_client_still_works(self):
        with TestClient(make_app()) as client:
            with client.websocket_connect(
                "/ws", headers={"origin": "http://testserver"}
            ) as ws:
                assert join_student(ws, "en").type == "joined"


class TestMessageSizeLimits:
    def test_oversized_text_is_refused_without_dropping_the_connection(self):
        """大きすぎるテキストは断るが、接続は維持する
        （先生の control が効かなくなる方が授業では困る）。"""
        with TestClient(make_app(max_text_bytes=256)) as client:
            with client.websocket_connect("/ws") as ws:
                ws.send_text("x" * 1000)
                msg = wait_for(ws, proto.ErrorMsg)
                assert msg.type == "error"
                assert msg.code == "too_large"
                # 接続は生きており、正規のメッセージは通る
                assert join_student(ws, "en").type == "joined"

    def test_the_text_limit_counts_bytes_not_characters(self):
        """日本語は1文字3バイト。文字数で測ると上限が実質3倍になる。"""
        with TestClient(make_app(max_text_bytes=256)) as client:
            with client.websocket_connect("/ws") as ws:
                ws.send_text("あ" * 100)  # 100文字 = 300バイト
                wait_for(ws, proto.ErrorMsg, code="too_large")

    def test_oversized_audio_frame_is_discarded_and_the_teacher_keeps_control(self):
        with TestClient(make_app(max_audio_bytes=3200)) as client:
            with client.websocket_connect("/ws") as teacher:
                join_teacher(teacher)
                teacher.send_json({"type": "control", "action": "start"})
                wait_for(teacher, proto.SessionStateMsg, state="live")
                teacher.send_bytes(b"\x00" * 100_000)  # 上限超過。捨てられる
                # 受信ループが生きていることを control の往復で示す
                teacher.send_json({"type": "control", "action": "pause"})
                wait_for(teacher, proto.SessionStateMsg, state="paused")
                assert wait_for(teacher, proto.Stats).audio_frames_rejected == 1


def test_unexpected_connection_error_closes_and_reconnect_restores_caption(monkeypatch, caplog):
    app = make_app()
    set_lang = app.state.lesson.set_lang

    async def fail_once(client, lang):
        monkeypatch.setattr(app.state.lesson, "set_lang", set_lang)
        raise RuntimeError("unexpected language switch failure")

    monkeypatch.setattr(app.state.lesson, "set_lang", fail_once)
    with TestClient(app) as client, client.websocket_connect("/ws") as teacher:
        join_teacher(teacher)
        start_session(teacher)
        with client.websocket_connect("/ws") as student:
            join_student(student, "en")
            send_utterance(teacher, 2000)
            assert wait_for(student, proto.Caption).seq == 1
            student.send_json({"type": "set_lang", "lang": "zh"})
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:
                    student.receive_text()
            assert closed.value.code == 1011

        with client.websocket_connect("/ws") as student:
            join_student(student, "zh", last_seq=0)
            restored = wait_for(student, proto.Caption)
            assert (restored.seq, restored.text) == (1, f"[zh] {PHRASE_2000}")
    assert any(
        record.name == "server.connection"
        and record.exc_info and str(record.exc_info[1]) == "unexpected language switch failure"
        for record in caplog.records
    )


class TestJoinTimeout:
    def test_unjoined_websocket_closes_after_join_timeout(self):
        with TestClient(make_app(ws_join_timeout_s=0.15)) as client:
            with client.websocket_connect("/ws") as ws:
                with pytest.raises(WebSocketDisconnect) as closed:
                    ws.receive_text()
                assert closed.value.code == 1008

    def test_joined_websocket_is_not_closed_by_join_timeout(self):
        import time

        with TestClient(make_app(ws_join_timeout_s=0.15)) as client:
            with client.websocket_connect("/ws") as ws:
                assert join_student(ws, "en").type == "joined"
                time.sleep(0.25)
                ws.send_json({"type": "set_lang", "lang": "zh"})
                ws.send_json({"type": "set_lang", "lang": "invalid"})
                err = wait_for(ws, proto.ErrorMsg)
                assert err.code == "bad_lang"
