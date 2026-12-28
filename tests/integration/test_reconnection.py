"""WS切断から授業への通知を通す疎通確認。"""
from server.ws_protocol import Caption, SessionStateMsg
from tests.helpers import (
    JOIN_CODE,
    PHRASE_1000,
    TEACHER_CODE,
    join_student,
    join_teacher,
    send_utterance,
    start_session,
    wait_for,
)


class TestTeacherDisconnect:
    def test_lost_replacement_notice_does_not_let_old_page_evict_the_teacher(self, client):
        with client.websocket_connect("/ws") as student:
            student.send_json({"type": "join", "role": "student", "lang": "en", "code": JOIN_CODE})
            assert "teacher_session" not in student.receive_json()
            with client.websocket_connect("/ws") as old:
                old.send_json({"type": "join", "role": "teacher", "code": TEACHER_CODE})
                session = old.receive_json().get("teacher_session")
                start_session(old)
                wait_for(student, SessionStateMsg, state="live")
            wait_for(student, SessionStateMsg, state="paused")
            with client.websocket_connect("/ws") as current:
                join_teacher(current)
                wait_for(student, SessionStateMsg, state="live")
                with client.websocket_connect("/ws") as retry:
                    retry.send_json({"type": "join", "role": "teacher", "code": TEACHER_CODE,
                                     "teacher_session": session})
                    assert retry.receive_json() == {"type": "join_rejected", "reason": "replaced"}
                send_utterance(current, key=1000)
                assert wait_for(student, Caption).ja == PHRASE_1000

    def test_current_page_can_retry_even_when_previous_join_response_was_lost(self, client):
        with client.websocket_connect("/ws") as first:
            first.send_json({"type": "join", "role": "teacher", "code": TEACHER_CODE})
            session = first.receive_json().get("teacher_session")
            assert session
            for _ in range(2):
                with client.websocket_connect("/ws") as retry:
                    msg = {"type": "join", "role": "teacher", "teacher_session": session}
                    retry.send_json({**msg, "code": JOIN_CODE})
                    assert retry.receive_json() == {"type": "join_rejected", "reason": "bad_code"}
                    retry.send_json({**msg, "code": TEACHER_CODE})
                    assert retry.receive_json()["teacher_session"] == session

    def test_disconnect_pauses_and_rejoin_resumes(self, client):
        with client.websocket_connect("/ws") as student:
            join_student(student, "en")
            with client.websocket_connect("/ws") as teacher:
                join_teacher(teacher)
                start_session(teacher)
                wait_for(student, SessionStateMsg, state="live")
            # 先生切断 → 自動一時停止バナー（E-07）
            wait_for(student, SessionStateMsg, state="paused")

            with client.websocket_connect("/ws") as teacher2:
                assert join_teacher(teacher2).type == "joined"
                # 再接続で自動再開
                wait_for(student, SessionStateMsg, state="live")
                send_utterance(teacher2, key=1000)
                assert wait_for(student, Caption).ja == PHRASE_1000
