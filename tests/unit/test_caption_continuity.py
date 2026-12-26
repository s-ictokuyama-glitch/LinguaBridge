"""言語の変更と再参加がライブ配信に重なる場合の字幕の完全性。"""

import asyncio
import time
from contextlib import asynccontextmanager

import pytest

from server.caption_delivery import CaptionDelivery
from server.mt.fake_engine import FakeTranslationEngine
from server.roster import Roster
from tests.helpers import RecordingSocket, make_ws_test_config


@asynccontextmanager
async def classroom(*, depth=50, watermark=128, engine=None, runner=None):
    config = make_ws_test_config()
    config.history_resend = depth
    config.limits.mt_replay_watermark = watermark
    roster = Roster(config.limits)
    warnings = []

    async def notify(code, message):
        warnings.append(code)

    delivery = CaptionDelivery(
        roster, config, engine or FakeTranslationEngine(["en", "zh"]), notify, runner=runner,
    )
    delivery.start()
    try:
        yield delivery, roster, warnings
        await delivery.drain(timeout=5)
    finally:
        await delivery.stop()
        await roster.aclose()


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
