"""Bounded exploration of real lesson recording code, not an unbounded proof."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from concurrent.futures import Executor, Future
from dataclasses import asdict, dataclass
import itertools
import json
import logging
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Event
import time
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
SYNC_COMMIT = "91dd1bb4fbc7a49c28c5bfbe1f2a4a501187d0a8"
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--depth", type=int, default=4, choices=range(0, 7))
parser.add_argument("--suite", choices=("all", "commands", "pending", "save", "publication", "append", "ending"),
                    default="all")
parser.add_argument("--json", type=Path)
parser.add_argument("--source-root", type=Path, default=ROOT)
parser.add_argument("--mutation-check", action="store_true")
args = parser.parse_args()
sys.path.insert(0, str(args.source_root.resolve()))

import numpy as np

from server import recording_files
from server.asr.fake_engine import FakeASREngine
from server.caption_history import Translation, Utterance
from server.config import AppConfig, RecordingConfig, VadConfig
from server.inference import InferenceRunner
from server.lesson import Lesson, RecordingSaveError
from server.mt.fake_engine import FakeTranslationEngine
from server.pipeline import Pipeline
from server.recorder import SessionRecorder, load_jsonl_entries
from server.roster import Roster
from server.turn.assembler import Turn


@dataclass
class Violation:
    property: str
    trace: list[str]
    expected: list[list[str]]
    actual: list[list[str]]


class ControlledExecutor(Executor):
    def __init__(self):
        self.pending = []

    def submit(self, fn, /, *positional, **keywords):
        future = Future()
        future.set_running_or_notify_cancel()
        self.pending.append((future, fn, positional, keywords))
        return future

    def complete(self):
        future, fn, positional, keywords = self.pending.pop(0)
        future.set_result(fn(*positional, **keywords))


class Classroom:
    def __init__(self, directory, *, asr_executor=None, mt_executor=None, recording_wait_s=30,
                 replay_watermark=None):
        config = AppConfig(vad=VadConfig(engine="energy", threshold=300))
        if replay_watermark is not None:
            config.limits.mt_replay_watermark = replay_watermark
        config.recording = RecordingConfig(default_on=True, out_dir=str(directory))
        config.turn.strategy = "simple"
        config.limits.asr_timeout_s = 90
        self.pipeline = Pipeline(
            Roster(), config, FakeASREngine(), FakeTranslationEngine(config.language_codes),
            asr_runner=InferenceRunner(asr_executor, name="asr"),
            mt_runner=InferenceRunner(mt_executor, name="mt"),
        )
        self.pipeline._tasks = [asyncio.create_task(self.pipeline._asr_worker())]
        self.lesson = Lesson(self.pipeline, config, join_code="1234", recording_wait_s=recording_wait_s)
        self.directory = directory
        self.state = "idle"
        self.recording = True
        self.generation = 0
        self.expected = {}
        self.trace = []
        self.saved_bytes = {}
        self.serial = 0

    async def control(self, action):
        self.trace.append(action)
        await self.lesson.control(action)
        next_state = self.lesson.state
        if self.state == "ended" and next_state != "ended":
            self.generation += 1
        self.state = next_state
        self.assert_immutable()

    async def speak(self):
        self.trace.append("confirmed_turn")
        if self.state != "live":
            return
        self.serial += 1
        marker = f"lesson{self.generation}-turn{self.serial}"
        if self.recording:
            self.expected[marker] = self.generation
        turn = Turn(marker, 0, 0.4, 0, time.monotonic(), 1, "strong_end")
        await self.pipeline._publish_turn(turn, closed_at=turn.closed_at)
        self.assert_immutable()

    def toggle(self, enabled):
        self.trace.append("record_on" if enabled else "record_off")
        self.recording = enabled
        self.lesson.set_recording(enabled)

    def assert_immutable(self):
        current = {p: p.read_bytes() for p in self.directory.rglob("*") if p.is_file()}
        for path, contents in self.saved_bytes.items():
            if current.get(path) != contents:
                raise AssertionError(f"saved recording changed at {self.trace}: {path.name}")
        if (self.lesson._recorder._written
                and (self.lesson._recording_task is None or self.lesson._recording_task.done())):
            self.saved_bytes = current

    def result(self):
        actual = sorted(
            sorted(json.loads(line)["ja"] for line in path.read_text(encoding="utf-8").splitlines())
            for path in self.directory.rglob("transcript.jsonl")
        )
        expected = sorted(
            sorted(marker for marker, owner in self.expected.items() if owner == generation)
            for generation in sorted(set(self.expected.values()))
        )
        if actual != expected:
            return Violation("recording_ownership", self.trace.copy(), expected, actual)
        return None

    async def close(self):
        await self.pipeline.stop()
        self.lesson._recording_executor.shutdown(wait=True)


async def command_case(commands, parent):
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        room = Classroom(Path(directory))
        try:
            await room.control("start")
            await room.speak()
            for command in commands:
                if command == "speak":
                    await room.speak()
                elif command.startswith("record_"):
                    room.toggle(command == "record_on")
                else:
                    await room.control(command)
            await room.control("end")
            return room.result()
        finally:
            await room.close()


async def settle(predicate, pipeline):
    for turn in range(200):
        for task in pipeline._tasks:
            if task.done():
                task.result()
        if predicate():
            return
        await asyncio.sleep(0 if turn < 20 else 0.005)
    raise RuntimeError("ASR barrier did not settle within 200 event-loop turns")


async def fail_publication(room, executor, fail_at):
    directory = next(room.directory.glob("*/transcript.jsonl")).parent

    def snapshot():
        return {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}

    provisional = snapshot()
    if set(provisional) != {"transcript.jsonl", "transcript.ja.md"}:
        raise RuntimeError(f"unexpected provisional files: {list(provisional)}")
    previous = {}
    replace = recording_files.replace_existing
    attempted = []

    def replace_then_fail(stage, target):
        if not attempted:
            # 遅着した発話は暫定版にも追記される。置換を始める直前の公開内容を退避。
            previous.update({name: (directory / name).read_bytes() for name in provisional})
        replace(stage, target)
        attempted.append(target.name)
        if target.name == fail_at:
            room.trace.append(f"failed_after_replace:{target.name}")
            raise OSError("replacement reported a late failure")

    task = room.lesson._recording_task
    with patch.object(recording_files, "replace_existing", replace_then_fail):
        executor.complete()
        await settle(task.done, room.pipeline)
    if fail_at not in attempted or not isinstance(task.exception(), RecordingSaveError):
        raise RuntimeError(f"publication fault was not reached: {attempted}")
    journal = previous["transcript.jsonl"]
    entries = [json.loads(line) for line in journal.splitlines()]
    actual = [[str(row["seq"]), row["ja"]] for row in entries]
    expected = [[str(i), text] for i, text in enumerate(room.expected, 1)]
    if actual != expected:
        return Violation("late_provisional_append", room.trace.copy(), expected, actual)
    if (not journal.startswith(provisional["transcript.jsonl"]) or not journal.endswith(b"\n")
            or provisional["transcript.ja.md"] != previous["transcript.ja.md"]):
        return Violation("provisional_prefix", room.trace.copy(), [["preserved"]], [["changed"]])
    restored = snapshot()
    if restored != previous or any(p.is_dir() for p in directory.iterdir()):
        changed = sorted(k for k in previous.keys() | restored.keys() if previous.get(k) != restored.get(k))
        changed.extend(p.name for p in directory.iterdir() if p.is_dir())
        return Violation("provisional_rollback", room.trace.copy(), [], [changed])
    await room.control("end")
    return room.result()


async def pending_case(schedule, restart, parent, *, fail_at=None):
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        executor = ControlledExecutor()
        room = Classroom(Path(directory), asr_executor=executor)
        pipeline = room.pipeline
        loop = asyncio.get_running_loop()
        loop_time = loop.time
        advance = 0.0
        timeouts = 0

        async def control_at_deadline(action):
            nonlocal advance, timeouts
            if not executor.pending:
                await room.control(action)
                return
            control = asyncio.create_task(room.control(action))
            await settle(lambda: control.done() or room.lesson._recording_task is not None, pipeline)
            await asyncio.sleep(0)  # Let control enter the real recording wait.
            if not control.done():
                advance += 30
                timeouts += 1
                if advance >= 90:
                    raise RuntimeError("recording waits reached the ASR deadline")
                room.trace.append("drain_timeout_with_ASR_pending")
            await control

        try:
            await room.control("start")
            await room.speak()
            room.trace.append("admit_old_audio")
            room.expected[FakeASREngine.PHRASES[1000]] = room.generation
            pcm = np.concatenate((np.full(6400, 1000, dtype=np.int16), np.zeros(19200, dtype=np.int16)))
            await pipeline.feed_audio(pcm.tobytes())
            await settle(lambda: len(executor.pending) == 1, pipeline)
            retry_restart = False
            retry_turn = False
            with patch.object(loop, "time", lambda: loop_time() + advance):
                for event in schedule:
                    if event == "asr_done":
                        room.trace.append(event)
                        if fail_at:
                            return await fail_publication(room, executor, fail_at), timeouts
                        executor.complete()
                        await settle(
                            lambda: pipeline._asr_backlog.is_idle and (room.lesson._recording_task is None or room.lesson._recording_task.done()),
                            pipeline,
                        )
                        if retry_restart:
                            room.trace.append("retry_restart_after_save")
                            await room.control(restart)
                            if restart == "pause":
                                await room.control("start")
                            if retry_turn:
                                await room.speak()
                    elif event == "restart":
                        await control_at_deadline(restart)
                        if executor.pending:
                            if room.lesson.state != "ended":
                                return Violation(
                                    "pending_restart_accepted", room.trace.copy(), [["ended"]], [[room.lesson.state]]
                                ), timeouts
                            room.trace.append("restart_refused_while_ASR_pending")
                            retry_restart = True
                        elif restart == "pause":
                            await room.control("start")
                    elif event == "next_turn":
                        if room.state == "ended":
                            room.trace.append("next_turn_deferred_until_restart")
                            retry_turn = True
                        else:
                            await room.speak()
                    else:
                        await control_at_deadline(event)
            await room.control("end")
            return room.result(), timeouts
        finally:
            await room.close()


async def save_case(restart, failure, parent):
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        room = Classroom(Path(directory))
        try:
            await room.control("start")
            await room.speak()
            recorder = room.lesson._recorder
            method = "write" if failure == "before_write" else "_write_markdown"
            with patch.object(SessionRecorder, method, side_effect=OSError("disk unavailable")):
                for action in ("end", restart, "pause", "start"):
                    await room.control(action)
                    if room.lesson.state != "ended":
                        raise AssertionError(f"unsaved recording accepted {action}: {room.trace}")
                    if room.lesson._recorder is not recorder:
                        raise AssertionError(f"unsaved recording replaced: {room.trace}")
            room.saved_bytes = {}
            await room.control(restart)
            if restart == "pause":
                await room.control("start")
            await room.speak()
            await room.control("end")
            return room.result()
        finally:
            await room.close()


async def append_case(parent, order, retry):
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        room = Classroom(Path(directory))
        try:
            await room.control("start")
            recorded = Utterance(1, 0, 1, "記録対象", 10)
            excluded = Utterance(2, 1, 2, "記録対象外", 10)
            room.lesson._record_utterance(recorded)
            room.toggle(False)
            room.lesson._record_utterance(excluded)
            expected = [(1, "記録対象", {})]
            for lang in order:
                for utterance in (recorded, excluded):
                    utterance.translations[lang] = Translation(lang, lang, "fixture", 1)
                    room.lesson._record_translation(utterance, lang)
                expected.append((1, "記録対象", {**expected[-1][2], lang: lang}))
            # Wait behind all appends on the single recording worker, before final compaction.
            await asyncio.get_running_loop().run_in_executor(room.lesson._recording_executor, lambda: None)
            paths = list(room.directory.rglob("transcript.jsonl"))
            if len(paths) != 1:
                return Violation("live_append", list(order), 1, len(paths))
            path = paths[0]

            def rows(entries):
                return [(e["seq"], e["ja"], {k: v["text"] for k, v in e["translations"].items()})
                        for e in entries]

            actual = rows(json.loads(line) for line in path.read_text("utf-8").splitlines())
            if actual != expected:
                return Violation("live_append", list(order), expected, actual)
            with path.open("ab") as stream:
                stream.write('{"seq":2,"ja":"次'.encode("utf-8")[:-1])
            recovered = rows(load_jsonl_entries(path))
            if recovered != expected[-1:]:
                return Violation("append_recovery", list(order), expected[-1:], recovered)
            expected_rows = expected[-1:]
            if retry:
                recorder = room.lesson._recorder
                with patch.object(recorder._files, "append_line", side_effect=OSError("disk full")):
                    try:
                        recorder.append_utterance(Utterance(3, 2, 3, "再試行", 10))
                    except OSError:
                        pass
                    else:
                        raise RuntimeError("append failure was not injected")
                recorder.append_utterance(Utterance(4, 3, 4, "次の発話", 10))
                expected_rows = [expected[-1], (3, "再試行", {}), (4, "次の発話", {})]
                recovered = rows(load_jsonl_entries(path))
                if recovered != expected_rows:
                    return Violation("retry_after_fragment", list(order), expected_rows, recovered)
                tail = rows(map(json.loads, path.read_bytes().splitlines()[-2:]))
                if tail != expected_rows[-2:]:
                    return Violation("append_order", list(order), expected_rows[-2:], tail)
            await room.control("end")
            compacted = rows(json.loads(line) for line in path.read_text("utf-8").splitlines())
            if compacted != expected_rows:
                return Violation("append_compaction", list(order), expected_rows, compacted)
        finally:
            await room.close()


class Student:
    def __init__(self):
        self.captions = []

    async def send_json(self, data):
        if data["type"] == "caption":
            self.captions.append([data["seq"], data["ja"], data["lang"], data["text"]])

    async def close(self, code=1000):
        pass


async def ending_case(parent, action, lang):
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        asr, mt = ControlledExecutor(), ControlledExecutor()
        room = Classroom(Path(directory), asr_executor=asr, mt_executor=mt, recording_wait_s=0.05)
        lesson, pipeline = room.lesson, room.pipeline
        pipeline.captions.start()
        socket = Student()
        client = await pipeline.roster.add(socket, "student", lang)
        target = "zh" if lang == "en" else "en"
        room.trace.extend([action, lang])
        try:
            await room.control("start")
            await room.speak()
            await settle(lambda: mt.pending, pipeline)
            mt.complete()
            await settle(lambda: len(socket.captions) == 1, pipeline)
            if action == "shutdown":
                for value in (1000, 2000):
                    pcm = np.concatenate((np.full(6400, value, dtype=np.int16), np.zeros(19200, dtype=np.int16)))
                    await pipeline.feed_audio(pcm.tobytes())
                await settle(lambda: asr.pending, pipeline)
                writing, release = Event(), Event()
                original = lesson._recorder._write_markdown

                def hold(*args, **kwargs):
                    writing.set()
                    if not release.wait(5):
                        raise RuntimeError("provisional save was never released")
                    return original(*args, **kwargs)

                with patch.object(lesson._recorder, "_write_markdown", hold):
                    stopping = asyncio.create_task(lesson.shutdown())
                    try:
                        await settle(writing.is_set, pipeline)
                        asr.complete()
                        await settle(lambda: mt.pending and asr.pending, pipeline)
                        mt.complete()
                        await settle(lambda: len(socket.captions) == 2, pipeline)
                    finally:
                        release.set()
                        await asyncio.wait_for(stopping, 5)
            else:
                await lesson.set_lang(client, target)
                await settle(lambda: mt.pending, pipeline)
                if action == "rejoin_during_save":
                    await room.control("end")
                if action in ("rejoin", "rejoin_before_leave", "rejoin_during_save"):
                    old = client
                    if action == "rejoin":
                        await lesson.leave(old)
                    client = await pipeline.roster.add(socket, "student", target)
                    await pipeline.captions.replay_history(client, 0)
                    if action != "rejoin":
                        await lesson.leave(old)
                await room.control("end")
                if action == "restart_while_pending":
                    await room.control("start")
                    if lesson.state != "ended":
                        return Violation("pending_switch_restart", room.trace, [["ended"]], [[lesson.state]])
                if action == "cancel":
                    await lesson.leave(client)
                else:
                    mt.complete()
                    await settle(lambda: len(socket.captions) == 2, pipeline)
                # 50ms は翻訳保留中に暫定保存させるための期限。実ディスクへの
                # 確定書き込みを制御の時間枠と混同せず、完了と次の開始を両方確認する。
                task = lesson._recording_task
                if task is None:
                    return Violation("no_recording_task", room.trace, [["save"]], [])
                await asyncio.shield(task)
                await room.control("start")
                if lesson.state != "live":
                    return Violation("switch_restart", room.trace, [["live"]], [[lesson.state]])
            expected_keys = [[1, lang]]
            if action != "cancel":
                expected_keys.append([2, lang] if action == "shutdown" else [1, target])
            delivered = [[seq, code] for seq, _, code, _ in socket.captions]
            if delivered != expected_keys:
                return Violation("ending_delivery", room.trace, expected_keys, delivered)
            return check_ending_record(room, socket.captions)
        finally:
            await room.close()


def check_ending_record(room, captions):
    path, = room.directory.rglob("transcript.jsonl")
    entries = load_jsonl_entries(path)
    expected = sorted(captions)
    actual = sorted([row["seq"], row["ja"], code, tr["text"]]
                    for row in entries for code, tr in row["translations"].items())
    if actual != expected:
        return Violation("ending_translations", room.trace, expected, actual)
    fields = {"seq", "created_at", "t_start", "t_end", "ja", "asr_ms", "translations"}
    for row in entries:
        if set(row) != fields:
            return Violation("ending_record_fields", room.trace, [sorted(fields)], [sorted(row)])
    for seq, ja, code, text in expected:
        for suffix, value in (("ja", ja), (code, text)):
            document = path.with_name(f"transcript.{suffix}.md")
            if not document.exists() or value not in document.read_text("utf-8"):
                return Violation("ending_markdown", room.trace, [[seq, suffix, value]], [])


async def live_switch_case(parent, action, lang):
    """ライブ完了までに接続か待ち行列が替わる。最後に発話1の切替訳だけを解放する。"""
    busy = action != "rejoin_during_live"
    target = "zh" if lang == "en" else "en"
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        mt = ControlledExecutor()
        room = Classroom(Path(directory), mt_executor=mt, recording_wait_s=0.05,
                         replay_watermark=1 if busy else None)
        lesson, pipeline = room.lesson, room.pipeline
        pipeline.captions.start()
        original, switched = Student(), Student()
        room.trace.extend([action, lang])
        try:
            await room.control("start")
            await pipeline.roster.add(original, "student", lang)
            if not busy:
                client = await pipeline.roster.add(Student(), "student", lang)
            await room.speak()
            await settle(lambda: mt.pending, pipeline)
            mt.complete()
            await settle(lambda: len(original.captions) == 1, pipeline)
            await room.speak()
            await settle(lambda: mt.pending, pipeline)
            if busy:
                client = await pipeline.roster.add(switched, "student", lang)
                await pipeline.captions.replay_history(client, 0)
                if action == "switch_before_congestion":
                    await lesson.set_lang(client, target)
                await room.speak()
                if action == "switch_during_congestion":
                    await lesson.set_lang(client, target)
            else:
                await lesson.set_lang(client, target)
                await lesson.leave(client)
            await room.control("end")
            if not busy:
                client = await pipeline.roster.add(switched, "student", target)
                await pipeline.captions.replay_history(client, 0)

            last = 3 if busy else 2
            for _ in range(2 * (last - 1)):
                await settle(lambda: mt.pending, pipeline)
                mt.complete()
            await settle(lambda: mt.pending, pipeline)
            await room.control("end")
            mt.complete()
            await settle(lambda: len(switched.captions) == last, pipeline)
            await asyncio.shield(lesson._recording_task)
            await room.control("start")
            if lesson.state != "live":
                return Violation("switch_restart", room.trace, [["live"]], [[lesson.state]])
            captions = original.captions + switched.captions
            expected = [[seq, lang] for seq in range(1, last + 1)]
            expected.extend([seq, target] for seq in range(2, last + 1))
            expected.append([1, target])
            delivered = [[seq, code] for seq, _, code, _ in captions]
            if delivered != expected:
                return Violation("ending_delivery", room.trace, expected, delivered)
            return check_ending_record(room, captions)
        finally:
            await room.close()


async def publication_switch_case(parent, action, lang):
    """確定用の内容を取り出す前後で接続・訳を変え、保存と次時限を照合する。"""
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        mt = ControlledExecutor()
        room = Classroom(Path(directory), mt_executor=mt, recording_wait_s=0.2)
        lesson, pipeline = room.lesson, room.pipeline
        pipeline.captions.start()
        socket = Student()
        client = await pipeline.roster.add(socket, "student", lang)
        target = "zh" if lang == "en" else "en"
        room.trace.extend([action, lang])
        writing, release = Event(), Event()
        original = lesson._recorder._write_markdown

        def hold(*args, **kwargs):
            writing.set()
            if not release.wait(5):
                raise RuntimeError("record publication was never released")
            return original(*args, **kwargs)

        try:
            await room.control("start")
            await room.speak()
            await settle(lambda: mt.pending, pipeline)
            mt.complete()
            await settle(lambda: len(socket.captions) == 1, pipeline)
            if action == "view_during_save":
                with patch.object(lesson._recorder, "_write_markdown", hold):
                    ending = asyncio.create_task(lesson.control("end"))
                    try:
                        await settle(writing.is_set, pipeline)
                        await lesson.set_lang(client, target)
                        await settle(lambda: mt.pending, pipeline)
                        mt.complete()
                        await settle(lambda: len(socket.captions) == 2, pipeline)
                    finally:
                        release.set()
                        await ending
                await asyncio.shield(lesson._recording_task)
                actual = [[seq, code] for seq, _, code, _ in socket.captions]
                if actual != [[1, lang], [1, target]]:
                    return Violation("ending_delivery", room.trace, [[1, lang], [1, target]], actual)
                error = check_ending_record(room, socket.captions[:1])
                if error:
                    return error
                if list(room.directory.rglob(f"transcript.{target}.md")):
                    return Violation("viewer_markdown", room.trace, [], [[target]])
                await room.control("start")
                return None
            await lesson.set_lang(client, target)
            if action == "reverted_after_rejoin":
                await settle(lambda: mt.pending, pipeline)
                replacement = await pipeline.roster.add(Student(), "student", target)
                await pipeline.captions.replay_history(replacement, 0)
                await lesson.leave(client)
                client = replacement
            reverted = action in ("reverted", "reverted_after_rejoin")
            if reverted:
                await lesson.set_lang(client, lang)
                other = await pipeline.roster.add(Student(), "student", target)
                await pipeline.captions.replay_history(other, 0)
                await settle(lambda: mt.pending, pipeline)
                await room.control("end")
                await room.control("start")
                mt.complete()
                if lesson.state != "live":
                    return Violation("ordinary_replay_blocked_start", room.trace, [["live"]], [[lesson.state]])
            elif action in ("two_switches", "separate_rejoins", "overlapping_replays"):
                await settle(lambda: mt.pending, pipeline)
                peer = await pipeline.roster.add(Student(), "student", lang)
                if action != "overlapping_replays":
                    await lesson.set_lang(peer, target)
                await lesson.leave(peer)
                await lesson.leave(client)
                first = await pipeline.roster.add(Student(), "student", target)
                await pipeline.captions.replay_history(first, 0)
                if action == "separate_rejoins":
                    await lesson.set_lang(first, lang)
                second = await pipeline.roster.add(socket, "student", target)
                await pipeline.captions.replay_history(second, 0)
                if action != "separate_rejoins":
                    await lesson.set_lang(first, lang)
                if await lesson.control("end") is not None:
                    return Violation("second_switch_lost", room.trace, [["pending"]], [["saved"]])
                mt.complete()
                await settle(lambda: len(socket.captions) == 2, pipeline)
                await asyncio.shield(lesson._recording_task)
            else:
                await settle(lambda: mt.pending, pipeline)
                await lesson.leave(client)
                with patch.object(lesson._recorder, "_write_markdown", hold):
                    ending = asyncio.create_task(lesson.control("end"))
                    try:
                        await settle(writing.is_set, pipeline)
                        replacement = await pipeline.roster.add(socket, "student", target)
                        await pipeline.captions.replay_history(replacement, 0)
                        if action in ("write_first", "second_rejoin"):
                            release.set()
                            if action == "second_rejoin":
                                await settle(
                                    lambda: ending.done() or replacement.id in pipeline.captions._recording_switches,
                                    pipeline,
                                )
                                other = await pipeline.roster.add(socket, "student", target)
                                await pipeline.captions.replay_history(other, 0)
                                await lesson.leave(replacement)
                            if await ending is not None:
                                return Violation("switch_saved_too_early", room.trace, [["pending"]], [["saved"]])
                        mt.complete()
                        await settle(lambda: len(socket.captions) == 2, pipeline)
                    finally:
                        release.set()
                        await ending
                await asyncio.shield(lesson._recording_task)
                await room.control("start")
                if lesson.state != "live":
                    return Violation("switch_restart", room.trace, [["live"]], [[lesson.state]])
            expected = [[1, lang]] if reverted else [[1, lang], [1, target]]
            actual = [[seq, code] for seq, _, code, _ in socket.captions]
            if actual != expected:
                return Violation("ending_delivery", room.trace, expected, actual)
            return check_ending_record(room, socket.captions)
        finally:
            release.set()
            while mt.pending:
                mt.complete()
            await room.close()


def mutation_check(parent):
    mutations = {
        "keep_cancelled_switch": (
            "client.switch_seqs.update(u.seq for u in utterances)",
            "for u in utterances:\n                u.interrupted_switches[lang] += 1",
            "ending",
            "ordinary_replay_blocked_start",
        ),
        "forget_overlapping_replay": (
            "self._transfer_resumed_switches(client)",
            "pass",
            "ending",
            "second_switch_lost",
        ),
        "merge_interrupted_switches": (
            "utterance.interrupted_switches[client.lang] += 1",
            "utterance.interrupted_switches[client.lang] = 1",
            "ending",
            "second_switch_lost",
        ),
        "accept_stale_snapshot": (
            "if self._recording_revision == revision:",
            "if True:",
            "ending",
            "ending_translations",
        ),
        "ignore_rejoin_at_publication": (
            "                await self.pipeline.captions.wait_recorded_switches()\n                if self._recording_revision",
            "                if self._recording_revision",
            "ending",
            "switch_saved_too_early",
        ),
        "forget_rejoin_during_save": (
            "while self._collect_recorded_switches():",
            "if self._collect_recorded_switches():",
            "ending",
            "switch_saved_too_early",
        ),
        "forget_switch_on_rejoin": (
            "yield from self._replays.items()",
            "pass",
            "ending",
            "ending_translations",
        ),
        "forget_active_replay": (
            "yield client_id, (utterance,)",
            "pass",
            "ending",
            "ending_translations",
        ),
        "forget_busy_switch": (
            "if before_end:",
            "if before_end and self._mt_queue.qsize() < self._limits.mt_replay_watermark:",
            "ending",
            "ending_translations",
        ),
        "skip_recorded_switch": (
            "async with self.pipeline.captions.finish_recorded_switches(self._recorder.is_recorded):",
            "if True:",
            "ending",
            "ending_translations",
        ),
        "skip_shutdown_rewrite": (
            "            if self._recording_changed:",
            "            if False:",
            "ending",
            "ending_markdown",
        ),
        "lose_late_translation": (
            "if not recorder.is_recorded(utterance.seq):",
            "if not self.recording or not recorder.is_recorded(utterance.seq):",
            "append",
            "live_append",
        ),
        "merge_fragment_with_retry": (
            r'line = b"\n" + line', "pass", "append", "retry_after_fragment",
        ),
        "forget_failed_append": (
            "self._pending_lines.append(", "self._pending_lines.clear()\n            self._pending_lines.append(",
            "append", "retry_after_fragment",
        ),
        "record_view_only_translation": (
            "if replay and self._recording_closed:", "if False:", "ending", "ending_translations",
        ),
        "remove_recorder_rotation": (
            "                    self._recorder = self._new_recorder()",
            "                    pass",
            "commands",
            "recording_ownership",
        ),
        "skip_save_before_rotation": (
            "                await self._finalize_lesson()\n                async with self._transition_lock:",
            "                async with self._transition_lock:",
            "save",
            "unsaved recording accepted",
        ),
        "seal_provisional_recording": (
            "            await self._write_recording(final=False)\n            raise",
            "            await self._write_recording(final=True)\n            raise",
            "pending",
            "recording_ownership",
        ),
        "skip_late_append": (
            "if self._written or first_created_at is None:",
            "if self._session_dir is not None or self._written or first_created_at is None:",
            "publication",
            "late_provisional_append",
        ),
        "skip_publication_rollback": (
            "                    self._restore(directory)",
            "                    pass",
            "publication",
            "provisional_rollback",
        ),
    }
    results = []
    for name, (before, after, suite, diagnostic) in mutations.items():
        with tempfile.TemporaryDirectory(dir=parent) as directory:
            scratch = Path(directory)
            shutil.copytree(args.source_root / "server", scratch / "server", ignore=shutil.ignore_patterns("__pycache__"))
            module = {
                "keep_cancelled_switch": "caption_delivery.py",
                "merge_interrupted_switches": "caption_delivery.py",
                "forget_overlapping_replay": "caption_delivery.py",
                "skip_late_append": "recorder.py",
                "merge_fragment_with_retry": "recording_files.py",
                "forget_failed_append": "recorder.py",
                "record_view_only_translation": "caption_delivery.py",
                "skip_publication_rollback": "recording_files.py",
                "forget_switch_on_rejoin": "caption_delivery.py",
                "forget_rejoin_during_save": "caption_delivery.py",
                "forget_active_replay": "caption_delivery.py",
                "forget_busy_switch": "caption_delivery.py",
            }
            product = scratch / "server" / module.get(name, "lesson.py")
            source = product.read_text(encoding="utf-8")
            if source.count(before) != 1:
                raise RuntimeError(f"mutation anchor changed: {name}; review the real code")
            product.write_text(source.replace(before, after), encoding="utf-8")
            command = [sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()),
                       "--source-root", str(scratch), "--suite", suite, "--depth", "4"]
            result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=120)
            detected = result.returncode == 1 and diagnostic in result.stdout + result.stderr
            if not detected:
                raise RuntimeError(f"mutation escaped or harness failed: {name}\n{result.stdout}\n{result.stderr}")
            product.write_text(source, encoding="utf-8")
            restored = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=120)
            if restored.returncode or json.loads(restored.stdout)["status"] != "PASS":
                raise RuntimeError(f"restored control failed: {name}\n{restored.stdout}\n{restored.stderr}")
            results.append({"mutation": name, "detected": detected, "restored": "PASS"})
    return results


async def explore(parent):
    failures = []
    counts = Counter()
    if args.suite in ("all", "ending"):
        actions = (
            "switch", "rejoin", "rejoin_before_leave", "rejoin_during_save",
            "restart_while_pending", "cancel", "shutdown",
        )
        for action, lang in itertools.product(actions, ("en", "zh")):
            result = await asyncio.wait_for(ending_case(parent, action, lang), 10)
            counts["ending"] += 1
            if result:
                failures.append(asdict(result))
        live_actions = ("rejoin_during_live", "switch_before_congestion", "switch_during_congestion")
        for action, lang in itertools.product(live_actions, ("en", "zh")):
            result = await asyncio.wait_for(live_switch_case(parent, action, lang), 10)
            counts["ending"] += 1
            if result:
                failures.append(asdict(result))
        publication_actions = (
            "reverted", "reverted_after_rejoin", "write_first", "translation_first", "second_rejoin",
            "two_switches", "separate_rejoins", "overlapping_replays", "view_during_save",
        )
        for action, lang in itertools.product(publication_actions, ("en", "zh")):
            result = await asyncio.wait_for(publication_switch_case(parent, action, lang), 10)
            counts["ending"] += 1
            if result:
                failures.append(asdict(result))
    if args.suite in ("all", "append"):
        for order, retry in itertools.product(itertools.permutations(("en", "zh")), (False, True)):
            result = await append_case(parent, order, retry)
            counts["append"] += 1
            if result:
                failures.append(asdict(result))
    if args.suite in ("all", "commands"):
        alphabet = ("start", "pause", "end", "speak", "record_on", "record_off")
        for length in range(args.depth + 1):
            for trace in itertools.product(alphabet, repeat=length):
                result = await command_case(trace, parent)
                counts["commands"] += 1
                if result:
                    failures.append(asdict(result))
    if args.suite in ("all", "pending"):
        for schedule in itertools.permutations(("asr_done", "end", "restart", "next_turn")):
            if not schedule.index("end") < schedule.index("restart") < schedule.index("next_turn"):
                continue
            for restart in ("start", "pause"):
                result, timeouts = await pending_case(schedule, restart, parent)
                counts["pending"] += 1
                counts["injected_drain_timeouts"] += timeouts
                if result:
                    failures.append(asdict(result))
    if args.suite in ("all", "save"):
        for restart, failure in itertools.product(("start", "pause"), ("before_write", "after_jsonl")):
            result = await save_case(restart, failure, parent)
            counts["save"] += 1
            if result:
                failures.append(asdict(result))
    if args.suite in ("all", "publication"):
        for name in ("transcript.jsonl", "transcript.ja.md"):
            result, _ = await pending_case(("end", "asr_done"), None, parent, fail_at=name)
            counts["publication"] += 1
            if result:
                failures.append(asdict(result))
    return {"counts": dict(counts), "violations": failures}


def main():
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory(prefix="linguabridge-recording-") as directory:
        report = asyncio.run(explore(Path(directory)))
        if args.mutation_check:
            report["mutations"] = mutation_check(Path(directory))
    report["scope"] = {
        "depth": args.depth,
        "source_root": str(args.source_root.resolve()),
        "python": sys.version.split()[0],
        "pending_asr_timeout_s": 90,
        "drain_timeout_s": 30,
        "ending_recording_wait_s": 0.05,
        "publication_switch_wait_s": 0.2,
    }
    report["status"] = "FAIL" if report["violations"] else "PASS"
    report["sync_commit"] = SYNC_COMMIT
    output = json.dumps(report, ensure_ascii=True, indent=2)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(output + "\n", encoding="utf-8")
    print(output)
    return int(bool(report["violations"]))


if __name__ == "__main__":
    raise SystemExit(main())
