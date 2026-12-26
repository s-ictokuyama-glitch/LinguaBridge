"""授業の参加、進行、記録のルール。"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
import uuid
import weakref
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Literal

from server import ws_protocol as proto
from server.caption_history import Utterance
from server.config import AppConfig
from server.pipeline import Pipeline
from server.rate_limit import JoinRateLimiter
from server.recorder import SessionRecorder
from server.roster import Client, ClientSocket


logger = logging.getLogger(__name__)
RECORDING_SAVE_FAILED_MESSAGE = "授業記録を保存できませんでした。保存先を確認し、もう一度「終了」を押してください。"


def generate_join_code() -> str:
    return f"{secrets.randbelow(10000):04d}"


class RecordingSaveError(Exception):
    pass


class Lesson:
    def __init__(self, pipeline: Pipeline, config: AppConfig, *, join_code: str,
                 teacher_code: str | None = None,
                 limiter: JoinRateLimiter | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 recording_wait_s: float = 30,
                 join_url_provider: Callable[[str], str] | None = None) -> None:
        self.pipeline = pipeline
        self.roster = pipeline.roster
        self.join_code = join_code
        self.teacher_code = (
            teacher_code if teacher_code is not None else f"{secrets.randbelow(1_000_000):06d}"
        )
        self._config = config
        self._limiter = limiter or JoinRateLimiter(clock=clock)
        self._join_url_provider = join_url_provider
        self.state: proto.SessionState = "idle"
        self.lesson_id = uuid.uuid4().hex[:12]
        self._teacher_session: str | None = None
        self.auto_paused = False
        self.recording = config.recording.default_on
        self._recording_wait_s = recording_wait_s
        self._recorder = self._new_recorder()
        self._recording_changed = False
        self._recording_revision = 0
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recording")
        self._recording_executor = executor
        self._recording_executor_finalizer = weakref.finalize(self, executor.shutdown, wait=False)
        self._recording_task: asyncio.Task[Path | None] | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        self._transition_lock = asyncio.Lock()
        self._control_version = 0
        pipeline.on_utterance = self._record_utterance
        pipeline.on_translation = self._record_translation

    def _new_recorder(self) -> SessionRecorder:
        return SessionRecorder(self._config.recording.resolved_out_dir,
                               self._config.language_codes)

    def _submit_live_append(self, fn: Callable[[], object]) -> None:
        self._recording_revision += 1
        self._recording_changed = True

        def _run() -> None:
            try:
                fn()
            except OSError:
                logger.warning("授業記録の逐次追記に失敗しました", exc_info=True)

        self._recording_executor.submit(_run)

    def _record_utterance(self, utterance: Utterance) -> None:
        if not self.recording:
            return
        recorder = self._recorder
        recorder.add(utterance)
        entry = recorder.snapshot_entry(utterance)
        self._submit_live_append(partial(recorder.append_utterance, utterance, entry))

    def _record_translation(self, utterance: Utterance, lang: str) -> None:
        recorder = self._recorder
        if not recorder.is_recorded(utterance.seq):
            return
        entry = recorder.snapshot_entry(utterance)
        self._submit_live_append(partial(recorder.append_translation, utterance, lang, entry))

    def _needs_recording_save(self) -> bool:
        return self.recording or self._recorder.has_entries or self._recording_task is not None

    async def _transition(self, state: proto.SessionState) -> None:
        if state != "ended":
            self.pipeline.cancel_idle_unload()
        await self.pipeline.set_accepting_audio(state == "live")
        if self.state == "live" and state != "live":
            await self.pipeline.flush_audio()
        self.state = state
        self.roster.broadcast(proto.SessionStateMsg(state=state, lesson_id=self.lesson_id).model_dump())
        if state == "live":
            self.pipeline.ensure_ready()
        elif state == "ended" and self._shutdown_task is None:
            self.pipeline.schedule_idle_unload()

    async def control(self, action: Literal["start", "pause", "end"]) -> Path | None:
        if self._shutdown_task is not None:
            return None
        if action != "end":
            self.pipeline.cancel_idle_unload()
        self._control_version += 1
        version = self._control_version
        states: dict[str, proto.SessionState] = {
            "start": "live", "pause": "paused", "end": "ended"
        }
        try:
            async with self._transition_lock:
                if self._shutdown_task is not None:
                    return None
                self.auto_paused = False
                restarting = self.state == "ended" and action != "end"
                if not restarting:
                    await self._transition(states[action])
            if restarting:
                # 記録の完了待ちは交代後の先生と共有し、最後の操作だけで時限を進める。
                await self._finalize_lesson()
                async with self._transition_lock:
                    if self._shutdown_task is not None or version != self._control_version:
                        return None
                    self._recorder = self._new_recorder()
                    self._recording_changed = False
                    self._recording_task = None
                    await self.pipeline.reset_lesson()
                    self.lesson_id = uuid.uuid4().hex[:12]
                    await self._transition(states[action])
            if action == "end" and self._needs_recording_save():
                return await self._finalize_lesson()
        except TimeoutError:
            self.roster.send_teacher(proto.ErrorMsg(
                code="recording_pending",
                message="前の授業の音声・翻訳を処理中です。保存完了後に再開できます。しばらく待ってから再度操作してください。",
            ).model_dump())
        except RecordingSaveError:
            pass
        return None

    async def _write_recording(self, *, final: bool) -> Path | None:
        loop = asyncio.get_running_loop()
        recorder = self._recorder
        self._recording_changed = False
        try:
            return await loop.run_in_executor(
                self._recording_executor,
                partial(recorder.write, final=final),
            )
        except OSError as error:
            logger.exception("授業記録の保存に失敗しました")
            self.roster.send_teacher(proto.ErrorMsg(
                code="recording_save_failed",
                message=RECORDING_SAVE_FAILED_MESSAGE,
            ).model_dump())
            raise RecordingSaveError("授業記録の保存に失敗しました") from error

    def _failed_recording_message(self) -> str | None:
        task = self._recording_task
        if task is not None and task.done() and not task.cancelled():
            if isinstance(task.exception(), RecordingSaveError):
                return RECORDING_SAVE_FAILED_MESSAGE
        return None

    async def _finish_recording(self) -> Path | None:
        async with self.pipeline.captions.finish_recorded_switches(self._recorder.is_recorded):
            await self.pipeline.drain(timeout=None, include_replays=False)
            await self.pipeline.captions.wait_recorded_switches()
            while True:
                # ディスク書き込み中にも切断前の切替訳を引き継ぐ生徒が戻り得る。
                revision = self._recording_revision
                saved = await self._write_recording(final=False)
                await self.pipeline.captions.wait_recorded_switches()
                if self._recording_revision == revision:
                    self._recorder.seal()
                    break
        if saved is not None:
            logger.info("授業記録を保存しました: %s", saved)
        return saved

    def _recording_finished(self, task: asyncio.Task[Path | None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None and not isinstance(error, RecordingSaveError):
            logger.error("授業記録の確定処理に失敗しました", exc_info=error)

    async def _finalize_lesson(self) -> Path | None:
        task = self._recording_task
        if task is not None and task.done() and not task.cancelled() and task.exception() is None:
            return None
        if task is None or task.done():
            task = asyncio.create_task(self._finish_recording(), name="recording-finalizer")
            task.add_done_callback(self._recording_finished)
            self._recording_task = task
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=self._recording_wait_s)
        except TimeoutError:
            if task.done():
                return task.result()
            await self._write_recording(final=False)
            raise

    async def shutdown(self) -> None:
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._shutdown(), name="lesson-shutdown")
        await asyncio.shield(self._shutdown_task)

    async def _shutdown(self) -> None:
        self.pipeline.cancel_idle_unload()
        try:
            async with self._transition_lock:
                if self.state != "ended":
                    await self._transition("ended")
            if self._needs_recording_save():
                with contextlib.suppress(TimeoutError, RecordingSaveError):
                    await self._finalize_lesson()
        finally:
            if self._recording_task is not None:
                self._recording_task.cancel()
                await asyncio.gather(self._recording_task, return_exceptions=True)
            await self.roster.aclose()
            self.pipeline.on_utterance = None
            self.pipeline.on_translation = None
            if self._recording_changed:
                # 暫定保存の読み出し後も、配信が終わるまでは原文と訳文が増え得る。
                with contextlib.suppress(RecordingSaveError):
                    await self._write_recording(final=False)
            await asyncio.to_thread(self._recording_executor.shutdown, wait=True)
            self._recording_executor_finalizer.detach()

    async def _auto_pause_if_teacher_missing(self) -> None:
        async with self._transition_lock:
            if self._shutdown_task is not None or self.roster.teacher() is not None or self.state != "live":
                return
            self.auto_paused = True
            await self._transition("paused")

    async def leave(self, client: Client) -> None:
        self.pipeline.captions.cancel_history(client)
        await self.roster.remove(client)
        if client.role == "teacher":
            await self._auto_pause_if_teacher_missing()

    def set_recording(self, on: bool) -> None:
        if self._shutdown_task is not None:
            return
        self.recording = on
        self.roster.broadcast(proto.RecordingState(on=on).model_dump())

    async def send_now(self, socket: ClientSocket, payload: dict) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(socket.send_json(payload),
                                   timeout=self._config.limits.send_timeout_s)

    async def join(self, socket: ClientSocket, current: Client | None,
                   msg: proto.JoinMessage, client_ip: str) -> Client | None:
        # 音声確定中の古い live を見せると、交代先の一時停止が次時限の操作になる。
        # 旧接続の切断や応答の送信中は遷移を妨げない。
        if msg.role == "teacher":
            async with self._transition_lock:
                session_state = self.state
        else:
            session_state = self.state
        if self._shutdown_task is not None:
            return current
        reason: proto.JoinRejectReason | None = None
        expected_code = self.teacher_code if msg.role == "teacher" else self.join_code
        if self._limiter.is_blocked(client_ip, role=msg.role):
            reason = "rate_limited"
        elif not msg.code.isascii() or not secrets.compare_digest(msg.code, expected_code):
            self._limiter.record_failure(client_ip, role=msg.role)
            reason = "bad_code"
        else:
            self._limiter.record_success(client_ip, role=msg.role)
            if (msg.role == "teacher" and msg.teacher_session is not None
                    and msg.teacher_session != self._teacher_session):
                reason = "replaced"
            elif msg.role == "student" and msg.lang not in self._config.language_codes:
                reason = "bad_lang"
            elif (msg.role == "student"
                  and not (current is not None and self.roster.contains(current)
                           and current.role == "student")
                  and len(self.roster.students()) >= self._config.limits.max_students):
                reason = "full"
        if reason is not None:
            payload = proto.JoinRejected(reason=reason).model_dump()
            if current is not None and self.roster.contains(current):
                self.roster.send(current, payload)
            else:
                await self.send_now(socket, payload)
            return current
        was_teacher = (
            current is not None and self.roster.contains(current)
            and current.role == "teacher"
        )
        if current is not None:
            self.pipeline.captions.cancel_history(current)
        teacher_join_code = self.join_code if msg.role == "teacher" else None
        teacher_join_url = (
            self._join_url_provider(self.join_code)
            if msg.role == "teacher" and self._join_url_provider is not None
            else None
        )
        # 明示的な参加は後勝ち。応答を失った自動再接続は同じ値で再試行できる。
        if msg.role == "teacher" and msg.teacher_session is None:
            self._teacher_session = uuid.uuid4().hex
        elif was_teacher and msg.role != "teacher":
            self._teacher_session = None
        client = await self.roster.add(
            socket, msg.role, msg.lang, current=current,
            initial=proto.Joined(
                seq_head=self.pipeline.captions.history.seq_head,
                history_from=self.pipeline.captions.history.history_from,
                languages=self._config.languages, session_state=session_state,
                recording=self.recording, speaking=self.pipeline.speaking,
                inference_state=(
                    "repreparing" if getattr(self.pipeline, "repreparing", False) else "ready"
                ),
                lesson_id=self.lesson_id,
                recording_save_error=self._failed_recording_message(),
                join_code=teacher_join_code,
                join_url=teacher_join_url,
                teacher_session=self._teacher_session if msg.role == "teacher" else None,
            ).model_dump(
                exclude={
                    "languages": {"__all__": {"prompt_name"}},
                    **(
                        {"recording_save_error": True, "join_code": True, "join_url": True,
                         "teacher_session": True}
                        if msg.role == "student"
                        else {}
                    ),
                }
            ),
        )
        if was_teacher and msg.role != "teacher":
            await self._auto_pause_if_teacher_missing()
        if msg.role == "student" and msg.last_seq is not None:
            replay_from = (
                0
                if (msg.lesson_id is not None and msg.lesson_id != self.lesson_id)
                or msg.last_seq > self.pipeline.captions.history.seq_head
                else msg.last_seq
            )
            await self.pipeline.captions.replay_history(client, replay_from)
            if self.state == "ended":
                self.pipeline.schedule_idle_unload()
        if msg.role == "teacher":
            async with self._transition_lock:
                if self._shutdown_task is None and self.roster.contains(client):
                    self.pipeline.on_teacher_joined()
                    if self.auto_paused:
                        self.auto_paused = False
                        await self._transition("live")
        return client

    async def set_lang(self, client: Client, lang: str) -> None:
        if (self._shutdown_task is not None or not self.roster.contains(client)
                or client.role != "student"):
            return
        if lang in self._config.language_codes:
            self.pipeline.captions.set_language(client, lang, before_end=self.state != "ended")
            if self.state == "ended":
                self.pipeline.schedule_idle_unload()
        else:
            self.roster.send(client, proto.ErrorMsg(
                code="bad_lang", message=f"未対応の言語: {lang}"
            ).model_dump())
