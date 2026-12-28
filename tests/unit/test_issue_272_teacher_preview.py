"""Issue #272: 先生向け翻訳プレビュー配信・drop_if_full 保護・Node UI テスト。"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from server import ws_protocol as proto
from server.caption_delivery import CaptionDelivery
from server.config import AppConfig, LimitsConfig, MtConfig
from server.mt.fake_engine import FakeTranslationEngine
from server.roster import Roster


class CapturingSocket:
    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.closed_code: int | None = None

    async def send_json(self, data: dict) -> None:
        self.frames.append(data)

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))

    async def close(self, code: int = 1000) -> None:
        self.closed_code = code


async def _noop_overload(_code: proto.ErrorCode, _msg: str) -> None:
    pass


def test_translation_preview_protocol_roundtrip() -> None:
    msg = proto.TranslationPreview(
        seq=3,
        lang="en",
        text="Hello class",
        untranslated=False,
        created_at="2026-01-02T03:04:05+09:00",
    )
    parsed = proto.parse_server_message(msg.model_dump_json())
    assert isinstance(parsed, proto.TranslationPreview)
    assert parsed.seq == 3
    assert parsed.lang == "en"
    assert parsed.text == "Hello class"
    assert parsed.untranslated is False


def test_live_caption_sends_single_preview_per_active_language_and_skips_replays() -> None:
    async def scenario() -> None:
        config = AppConfig(mt=MtConfig(engine="fake", cache_size=0))
        roster = Roster(config.limits)
        teacher_ws = CapturingSocket()
        en1_ws = CapturingSocket()
        en2_ws = CapturingSocket()
        zh_ws = CapturingSocket()
        await roster.add(teacher_ws, "teacher")
        await roster.add(en1_ws, "student", "en")
        await roster.add(en2_ws, "student", "en")
        await roster.add(zh_ws, "student", "zh")

        delivery = CaptionDelivery(roster, config, FakeTranslationEngine(["en", "zh"]), _noop_overload)
        delivery.start()
        try:
            u1 = delivery.history.append(t_start=0.0, t_end=1.0, text_ja="おはようございます", asr_ms=10)
            await delivery.publish(u1, closed_at=0.0)
            await delivery.drain(timeout=5)
            await asyncio.sleep(0.05)

            previews = [f for f in teacher_ws.frames if f["type"] == "translation_preview"]
            # en は生徒 2 名いても 1 通、zh は 1 通
            assert sorted((p["seq"], p["lang"], p["text"], p["untranslated"]) for p in previews) == [
                (1, "en", "[en] おはようございます", False),
                (1, "zh", "[zh] おはようございます", False),
            ]

            # 再接続リプレイでは先生へ翻訳プレビューを再送しない
            late_ws = CapturingSocket()
            late_client = await roster.add(late_ws, "student", "en")
            before_count = len(previews)
            await delivery.replay_history(late_client, last_seq=0)
            await delivery.drain(timeout=5)
            await asyncio.sleep(0.05)
            after_previews = [f for f in teacher_ws.frames if f["type"] == "translation_preview"]
            assert len(after_previews) == before_count
        finally:
            await delivery.stop()
            await roster.aclose()

    asyncio.run(scenario())


def test_translation_preview_drops_when_teacher_downlink_full_without_disconnecting() -> None:
    async def scenario() -> None:
        gate = asyncio.Event()

        class BlockedTeacherSocket(CapturingSocket):
            def __init__(self) -> None:
                super().__init__()
                self.blocked = asyncio.Event()

            async def send_json(self, data: dict) -> None:
                self.blocked.set()
                await gate.wait()
                await super().send_json(data)

        config = AppConfig(
            mt=MtConfig(engine="fake", cache_size=0),
            limits=LimitsConfig(send_queue_max=2, send_timeout_s=5.0),
        )
        roster = Roster(config.limits)
        teacher_ws = BlockedTeacherSocket()
        student_ws = CapturingSocket()
        teacher = await roster.add(teacher_ws, "teacher")
        await roster.add(student_ws, "student", "en")

        # 先生の送信キューを maxsize - 1 で埋める
        roster.send(teacher, {"type": "speaking", "on": True})
        await asyncio.wait_for(teacher_ws.blocked.wait(), timeout=2)
        roster.send(teacher, {"type": "speaking", "on": False})

        delivery = CaptionDelivery(roster, config, FakeTranslationEngine(["en"]), _noop_overload)
        delivery.start()
        try:
            u1 = delivery.history.append(t_start=0.0, t_end=1.0, text_ja="テスト", asr_ms=10)
            await delivery.publish(u1, closed_at=0.0)
            await delivery.drain(timeout=5)
            gate.set()
            await asyncio.sleep(0.05)
            # プレビューは間引かれ、先生接続は切断されない
            assert teacher_ws.closed_code is None
            assert roster.contains(teacher)
        finally:
            gate.set()
            await delivery.stop()
            await roster.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("capacity", [4, 64])
def test_confirmed_frames_reclaim_space_from_queued_teacher_notices(capacity) -> None:
    async def scenario() -> None:
        roster = Roster(LimitsConfig(send_queue_max=capacity))
        ws = CapturingSocket()
        teacher = await roster.add(ws, "teacher")
        required = [{"type": "asr_final", "seq": seq} for seq in range(1, capacity + 1)]
        try:
            assert roster.send_teacher(required[0])
            for i in range(capacity - 2):
                kind = ("translation_preview", "stats", "turn.partial")[i % 3]
                assert roster.send_teacher({"type": kind}, drop_if_full=True)
            for frame in required[1:]:
                assert roster.send_teacher(frame)
            assert roster.contains(teacher)
        finally:
            await roster.aclose()
        assert ws.closed_code is None
        assert ws.frames == required

    asyncio.run(scenario())


def test_accepted_history_stays_required_when_the_same_socket_becomes_teacher() -> None:
    async def scenario() -> None:
        roster = Roster(LimitsConfig(send_queue_max=3))
        ws = CapturingSocket()
        student = await roster.add(ws, "student", "en")
        first = {"type": "caption", "seq": 1}
        state = {"type": "session", "state": "ended"}
        final = {"type": "asr_final", "seq": 2}
        try:
            assert roster.send(student, first, drop_if_full=True)
            await roster.add(ws, "teacher", current=student)
            assert roster.send_teacher({"type": "stats"}, drop_if_full=True)
            roster.broadcast(state)
            assert roster.send_teacher(final)
        finally:
            await roster.aclose()
        assert ws.frames == [first, state, final]

    asyncio.run(scenario())


def test_live_fallback_sends_untranslated_preview_to_teacher() -> None:
    class FailingMT(FakeTranslationEngine):
        def translate(self, text_ja: str, target_lang: str) -> str:
            raise RuntimeError("mt down")

    async def scenario() -> None:
        config = AppConfig(mt=MtConfig(engine="fake", cache_size=0))
        roster = Roster(config.limits)
        teacher_ws = CapturingSocket()
        student_ws = CapturingSocket()
        await roster.add(teacher_ws, "teacher")
        await roster.add(student_ws, "student", "en")

        delivery = CaptionDelivery(roster, config, FailingMT(["en"]), _noop_overload)
        delivery.start()
        try:
            u1 = delivery.history.append(t_start=0.0, t_end=1.0, text_ja="原文のまま", asr_ms=10)
            await delivery.publish(u1, closed_at=0.0)
            await delivery.drain(timeout=5)
            await asyncio.sleep(0.05)

            previews = [f for f in teacher_ws.frames if f["type"] == "translation_preview"]
            assert [(p["seq"], p["lang"], p["text"], p["untranslated"]) for p in previews] == [
                (1, "en", "原文のまま", True),
            ]
        finally:
            await delivery.stop()
            await roster.aclose()

    asyncio.run(scenario())


def test_issue_272_teacher_ui_node_suite() -> None:
    node = shutil.which("node")
    assert node is not None
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [node, "--test", "tests/issue_272_teacher_ui.cjs"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
