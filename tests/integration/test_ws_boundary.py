"""WebSocket境界の機能テスト（イシュー#10 受け入れ基準）。

インプロセスでサーバーを起動し、テストが先生クライアントと生徒クライアントを
演じる。ASR/翻訳は決定的フェイク（conftest で注入）。
以後のスライス（#11〜）もこの様式でテストを書く。
"""

from __future__ import annotations

import time

from server.ws_protocol import AsrFinal, Caption, SessionStateMsg
from tests import helpers


def test_only_teacher_code_can_join_as_teacher_and_start(client):
    with client.websocket_connect("/ws") as ws:
        for role, code in (("teacher", helpers.JOIN_CODE), ("student", helpers.TEACHER_CODE)):
            ws.send_json({"type": "join", "role": role, "code": code, "lang": "en"})
            assert ws.receive_json() == {"type": "join_rejected", "reason": "bad_code"}
        assert helpers.join_teacher(ws).type == "joined"
        helpers.start_session(ws)


def test_student_join_cannot_reset_teacher_code_failures(client):
    for attempt in range(5):
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "join", "role": "teacher", "code": helpers.JOIN_CODE})
            assert ws.receive_json() == {"type": "join_rejected", "reason": "bad_code"}
        if attempt < 4:
            with client.websocket_connect("/ws") as ws:
                assert helpers.join_student(ws, "en").type == "joined"
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "join", "role": "teacher", "code": helpers.TEACHER_CODE})
        assert ws.receive_json() == {"type": "join_rejected", "reason": "rate_limited"}


class TestJoin:
    def test_student_join_ok(self, client):
        with client.websocket_connect("/ws") as student:
            msg = helpers.join_student(student, "en")
            assert msg.type == "joined"
            assert msg.seq_head == 0
            assert msg.history_from == 1  # 履歴なし＝次に発行されるseq
            assert msg.session_state == "idle"
            assert [lang.code for lang in msg.languages] == ["en", "zh"]



class TestCaptionFlow:
    def test_teacher_speech_reaches_student_in_selected_lang(self, client):
        with client.websocket_connect("/ws") as teacher, client.websocket_connect("/ws") as student:
            assert helpers.join_student(student, "en").type == "joined"
            assert helpers.join_teacher(teacher).type == "joined"
            helpers.start_session(teacher)
            helpers.wait_for(student, SessionStateMsg, state="live")

            helpers.send_utterance(teacher, key=2000)

            cap = helpers.wait_for(student, Caption)
            assert cap.seq == 1
            assert cap.lang == "en"
            assert cap.ja == helpers.PHRASE_2000
            assert cap.text == f"[en] {helpers.PHRASE_2000}"
            assert cap.delay_ms >= 0

            # 先生には日本語の確定結果が届く（ライブ文字起こし用）
            final = helpers.wait_for(teacher, AsrFinal)
            assert final.seq == 1
            assert final.ja == helpers.PHRASE_2000



class TestHttpEndpoints:
    def test_api_config_exposes_languages(self, client):
        res = client.get("/api/config")
        assert res.status_code == 200
        body = res.json()
        assert [lang["code"] for lang in body["languages"]] == ["en", "zh"]

    def test_student_page_served_on_root(self, client):
        res = client.get("/")
        assert res.status_code == 200
        assert "text/html" in res.headers["content-type"]

    def test_teacher_page_served(self, client):
        res = client.get("/teacher")
        assert res.status_code == 200

    def test_ready_ok(self, client):
        # warmup は背後で走るため、ロード完了(200)までポーリングする
        for _ in range(200):
            if client.get("/ready").status_code == 200:
                break
            time.sleep(0.02)
        assert client.get("/ready").status_code == 200

    def test_teacher_info_returns_join_code(self, client):
        res = client.get("/api/teacher-info")
        assert res.status_code == 200
        body = res.json()
        assert body["code"] == helpers.JOIN_CODE
        assert "join_url" in body
