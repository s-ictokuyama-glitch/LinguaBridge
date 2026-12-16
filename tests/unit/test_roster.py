import asyncio

from server.config import LimitsConfig
from server.roster import Roster
from tests.helpers import RecordingSocket, wait_for


def test_routes_and_idempotent_removal():
    async def scenario():
        roster = Roster()
        teacher, en, zh = RecordingSocket(), RecordingSocket(), RecordingSocket()
        t = await roster.add(teacher, "teacher")
        a = await roster.add(en, "student", "en")
        b = await roster.add(zh, "student", "zh")
        assert roster.active_langs() == {"en", "zh"}
        roster.send_teacher({"type": "teacher"})
        roster.send_language("en", {"type": "caption"})
        roster.broadcast({"type": "all"})
        await wait_for(teacher, "all")
        await wait_for(en, "all")
        await wait_for(zh, "all")
        assert [m["type"] for m in teacher.sent] == ["teacher", "all"]
        assert [m["type"] for m in en.sent] == ["caption", "all"]
        assert [m["type"] for m in zh.sent] == ["all"]
        await roster.remove(b)
        await roster.remove(b, close_code=1000)
        assert zh.closed_with is None
        assert roster.active_langs() == {"en"}
        await roster.retry(a)
        assert en.closed_with == 1013
        await roster.remove(t, close_code=1000)
        assert teacher.closed_with == 1000
        assert not roster.clients
    asyncio.run(scenario())


def test_teacher_replacement_registers_before_old_transport_closes():
    async def scenario():
        roster = Roster()
        closed = asyncio.Event()
        class OldSocket(RecordingSocket):
            async def close(self, code=1000):
                assert roster.teacher().ws is replacement
                await super().close(code)
                closed.set()
        old = OldSocket()
        await roster.add(old, "teacher")
        replacement = RecordingSocket()
        current = await roster.add(replacement, "teacher", initial={"type": "joined"})
        assert roster.teacher() is current
        await asyncio.wait_for(closed.wait(), 5)
        assert old.closed_with == 4000
        await wait_for(replacement, "joined")
        await roster.aclose()
    asyncio.run(scenario())


def test_teacher_replacement_does_not_block_on_stalled_old_socket():
    async def scenario():
        roster = Roster(LimitsConfig(send_timeout_s=5.0))
        close_entered, release_close = asyncio.Event(), asyncio.Event()

        class StalledOldSocket(RecordingSocket):
            async def close(self, code=1000):
                close_entered.set()
                await release_close.wait()
                await super().close(code)

        old = StalledOldSocket()
        old_client = await roster.add(old, "teacher")
        replacement = RecordingSocket()
        current = await asyncio.wait_for(
            roster.add(replacement, "teacher", initial={"type": "joined"}),
            timeout=0.5,
        )
        assert roster.teacher() is current
        assert not roster.contains(old_client)
        await wait_for(replacement, "joined")
        await asyncio.wait_for(close_entered.wait(), 1.0)
        assert old.closed_with is None
        release_close.set()
        await asyncio.wait_for(roster.aclose(), 1.0)
        assert old.closed_with == 4000
        assert not roster._closing_tasks

    asyncio.run(scenario())


def test_send_teacher_drop_if_full_preserves_teacher_connection():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        class SlowSocket(RecordingSocket):
            async def send_json(self, data):
                entered.set()
                await release.wait()
                await super().send_json(data)

        roster = Roster(LimitsConfig(send_queue_max=2, send_timeout_s=5.0))
        teacher = SlowSocket()
        await roster.add(teacher, "teacher")
        assert roster.send_teacher({"type": "stats", "n": 0}) is True
        await asyncio.wait_for(entered.wait(), 1.0)
        assert roster.send_teacher({"type": "stats", "n": 1}, drop_if_full=True) is True
        assert roster.send_teacher({"type": "stats", "n": 2}, drop_if_full=True) is False
        assert teacher.closed_with is None
        assert roster.send_teacher({"type": "asr_final", "seq": 1}) is True
        release.set()
        await wait_for(teacher, "asr_final", seq=1)
        assert teacher.closed_with is None
        await roster.aclose()

    asyncio.run(scenario())


def test_overflow_closes_only_slow_connection():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        class SlowSocket(RecordingSocket):
            async def send_json(self, data):
                entered.set()
                await release.wait()
                await super().send_json(data)
        roster = Roster(LimitsConfig(send_queue_max=2))
        slow, fast = SlowSocket(), RecordingSocket()
        await roster.add(slow, "student", "en")
        await roster.add(fast, "student", "en")
        roster.broadcast({"type": "caption", "seq": 0})
        await entered.wait()
        await wait_for(fast, "caption", seq=0)
        for seq in range(1, 4):
            roster.broadcast({"type": "caption", "seq": seq})
            await wait_for(fast, "caption", seq=seq)
        assert slow.closed_with == 1013
        assert fast.closed_with is None
        release.set()
        await roster.aclose()
    asyncio.run(scenario())


def test_same_socket_language_rejoin_delivers_old_captions_before_joined():
    async def scenario():
        entered, release, rejoining = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class GatedSocket(RecordingSocket):
            async def send_json(self, data):
                if data.get("lang") == "en":
                    entered.set()
                    await release.wait()
                await super().send_json(data)

        roster = Roster()
        socket, observer = GatedSocket(), RecordingSocket()
        old = await roster.add(socket, "student", "en")
        await roster.add(observer, "teacher")
        roster.send_language("en", {"type": "caption", "lang": "en", "seq": 1})
        await asyncio.wait_for(entered.wait(), 5)
        roster.send_language("en", {"type": "caption", "lang": "en", "seq": 2})

        async def rejoin():
            rejoining.set()
            return await roster.add(socket, "student", "zh", current=old,
                                    initial={"type": "joined"})

        task = asyncio.create_task(rejoin())
        try:
            await rejoining.wait()
            roster.send_language("zh", {"type": "caption", "lang": "zh", "seq": 3})
            roster.send_teacher({"type": "barrier"})
            await wait_for(observer, "barrier")
        finally:
            release.set()
        current = await task
        assert not roster.contains(old)
        assert roster.contains(current)
        assert roster.active_langs() == {"zh"}
        await roster.aclose()
        assert socket.sent == [
            {"type": "caption", "lang": "en", "seq": 1},
            {"type": "caption", "lang": "en", "seq": 2},
            {"type": "joined"},
            {"type": "caption", "lang": "zh", "seq": 3},
        ]
        assert socket.closed_with is None
    asyncio.run(scenario())
