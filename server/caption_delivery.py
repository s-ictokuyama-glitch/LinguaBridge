"""確定した発話をライブ配信し、字幕の復元と言語切替を処理する。"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial

from server import ws_protocol as proto
from server.caption_history import CaptionHistory, Translation, Utterance
from server.config import AppConfig
from server.delivery import OutgoingPayload, encode_payload
from server.inference import (
    InferenceFailed, InferenceRunner, InferenceSucceeded, InferenceTimedOut, Runner, finish_cleanup,
)
from server.latency import LatencySamples
from server.model_files import TranslationModelError
from server.mt.base import TranslationEngine
from server.mt.cache import (
    CacheKey,
    CacheStats,
    TranslationCache,
    hash_context,
    normalize_source_for_cache,
)
from server.mt.filler import strip_fillers_for_mt
from server.roster import Client, Roster
from server.turn.assembler import Turn

logger = logging.getLogger(__name__)

_SOURCE_LANG = "ja"


@dataclass
class MTJob:
    utterance: Utterance
    lang: str
    closed_at: float  # 発話確定時刻（monotonic）。delay_ms の起点
    recipient_ids: tuple[str, ...] = ()
    replay: bool = False
    lesson_epoch: int = 0
    vad_wait_ms: int = 0


@dataclass
class HistoryRefresh:
    lang: str
    utterances: deque[Utterance]
    required_seqs: set[int] = field(default_factory=set)


@dataclass(frozen=True)
class CaptionMetrics:
    median_delay_ms: int
    median_mt_ms: int
    cache: CacheStats
    calls: int
    p95_delay_ms: int = 0
    max_delay_ms: int = 0
    median_vad_wait_ms: int = 0
    median_e2e_delay_ms: int = 0
    p95_e2e_delay_ms: int = 0
    max_e2e_delay_ms: int = 0
    delay_by_lang: dict[str, dict[str, int]] = field(default_factory=dict)


def _accepts_context(engine: TranslationEngine) -> bool:
    """translate(text_ja, target_lang, context) の第3位置引数を受け取れるか判定する。"""
    translate = getattr(engine, "translate", None)
    if translate is None:
        return False
    try:
        params = list(inspect.signature(translate).parameters.values())
    except (TypeError, ValueError):
        return False
    if any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 3


def _caption_payload(utterance: Utterance, translation: Translation, delay_ms: int) -> dict:
    return proto.Caption(
        seq=utterance.seq, ja=utterance.text_ja, text=translation.text,
        lang=translation.lang, delay_ms=delay_ms,
        created_at=utterance.created_at.isoformat(),
    ).model_dump()


def _fallback_caption_payload(utterance: Utterance, lang: str, delay_ms: int) -> dict:
    return proto.Caption(
        seq=utterance.seq, ja=utterance.text_ja, text=utterance.text_ja,
        lang=lang, delay_ms=delay_ms, untranslated=True,
        created_at=utterance.created_at.isoformat(),
    ).model_dump()


def _translation_preview_payload(
    utterance: Utterance, lang: str, text: str, *, untranslated: bool = False,
) -> dict:
    return proto.TranslationPreview(
        seq=utterance.seq,
        lang=lang,
        text=text,
        untranslated=untranslated,
        created_at=utterance.created_at.isoformat(),
    ).model_dump()


class CaptionDelivery:
    def __init__(
        self, roster: Roster, config: AppConfig, mt_engine: TranslationEngine,
        notify_overload: Callable[[proto.ErrorCode, str], Awaitable[None]],
        *, runner: Runner | None = None,
    ) -> None:
        self.roster = roster
        self.history = CaptionHistory(config.history_resend)
        self._limits = config.limits
        self._notify_overload = notify_overload
        self._mt_runner = runner if runner is not None else InferenceRunner(name="mt")
        self._worker_task: asyncio.Task[None] | None = None
        self._stop_task: asyncio.Task[None] | None = None
        self._calls = 0
        self._delay_samples = LatencySamples()
        self._mt_ms_samples = LatencySamples()
        self._vad_wait_samples = LatencySamples()
        self._e2e_delay_samples = LatencySamples()
        self._delay_by_lang: dict[str, LatencySamples] = {}
        self._mt = mt_engine
        self._mt_engine_name = config.mt.engine
        self._context_utterances = config.mt.context_utterances
        self._filler_removal = config.mt.filler_removal
        self._mt_accepts_context = _accepts_context(mt_engine)
        engine_glossary_hash = getattr(mt_engine, "glossary_hash", "")
        self._glossary_hash = engine_glossary_hash if isinstance(engine_glossary_hash, str) else ""
        # 発話をまたぐ翻訳キャッシュ（#26 B-4）。「はい」「もう一度言います」のような
        # 繰り返しで Hy-MT2 を叩かない。**有界**（config で 0 にすると無効）
        self._mt_cache = TranslationCache(config.mt.cache_size)
        # モデル版はキーの一部。設定を変えたあとに古い設定の訳が返るのを防ぐ
        self._mt_model_version = mt_engine.model_version
        self._mt_queue: asyncio.Queue[MTJob] = asyncio.Queue(maxsize=config.limits.mt_queue_max)
        self._replays: OrderedDict[str, deque[Utterance]] = OrderedDict()
        self._mt_work = asyncio.Event()
        self._mt_idle = asyncio.Event()
        self._mt_idle.set()
        self._live_idle = asyncio.Event()
        self._live_idle.set()
        self._live_busy = False
        self._history_refreshes: OrderedDict[str, HistoryRefresh] = OrderedDict()
        self._inflight_live_count: dict[int, int] = {}
        self._inflight_live_meta: dict[int, tuple[Utterance, float, int, int]] = {}
        self._inflight_live_langs: dict[int, set[str]] = {}
        self._caption_receipt_limit = 2 * config.history_resend
        self._lesson_epoch = 0
        self._lang_schedule_cursor = 0
        self._prepared_mt_cache: tuple[int, int, str, tuple[str, ...], str] | None = None
        self.on_translation: Callable[[Utterance, str], None] | None = None

    def start(self) -> None:
        self._worker_task = asyncio.create_task(self._mt_worker(), name="mt-worker")

    async def stop(self) -> None:
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop())
        await finish_cleanup(self._stop_task)

    async def _stop(self) -> None:
        if self._worker_task is not None:
            self._worker_task.cancel()
            await asyncio.gather(self._worker_task, return_exceptions=True)
            self._worker_task = None
        self._replays.clear()
        self._history_refreshes.clear()
        self._inflight_live_count.clear()
        self._inflight_live_meta.clear()
        self._inflight_live_langs.clear()
        await self._mt_runner.aclose()

    async def warmup(self) -> InferenceSucceeded[None] | InferenceTimedOut | InferenceFailed:
        return await self._mt_runner.run(self._mt.warmup, timeout=None)

    async def drain(self, timeout: float | None) -> None:
        await asyncio.wait_for(self._mt_idle.wait(), timeout=timeout)

    async def drain_live(self, timeout: float | None) -> None:
        await asyncio.wait_for(self._live_idle.wait(), timeout=timeout)

    def _sync_live_idle(self) -> None:
        if not self._live_busy and self._mt_queue.empty():
            self._live_idle.set()
        else:
            self._live_idle.clear()

    def _notify_translation(self, utterance: Utterance, lang: str) -> None:
        if self.on_translation is not None:
            self.on_translation(utterance, lang)

    @property
    def queue_depth(self) -> int:
        return self._mt_queue.qsize()

    def reset_latency(self) -> None:
        self._delay_samples.clear()
        self._mt_ms_samples.clear()
        self._vad_wait_samples.clear()
        self._e2e_delay_samples.clear()
        self._delay_by_lang.clear()

    def reset_lesson(self) -> None:
        self._lesson_epoch += 1
        self._lang_schedule_cursor = 0
        self._prepared_mt_cache = None
        self.history.clear()
        self._mt_cache.clear()
        self._replays.clear()
        self._history_refreshes.clear()
        self._inflight_live_count.clear()
        self._inflight_live_meta.clear()
        self._inflight_live_langs.clear()
        self._sync_live_idle()
        self.reset_latency()
        for client in self.roster.clients:
            client.caption_languages.clear()

    def metrics(self) -> CaptionMetrics:
        return CaptionMetrics(
            median_delay_ms=self._delay_samples.median_ms(),
            median_mt_ms=self._mt_ms_samples.median_ms(),
            cache=self._mt_cache.stats(),
            calls=self._calls,
            p95_delay_ms=self._delay_samples.p95_ms(),
            max_delay_ms=self._delay_samples.max_ms(),
            median_vad_wait_ms=self._vad_wait_samples.median_ms(),
            median_e2e_delay_ms=self._e2e_delay_samples.median_ms(),
            p95_e2e_delay_ms=self._e2e_delay_samples.p95_ms(),
            max_e2e_delay_ms=self._e2e_delay_samples.max_ms(),
            delay_by_lang={
                lang: samples.summary()
                for lang, samples in sorted(self._delay_by_lang.items())
            },
        )

    def confirm(self, turn: Turn) -> Utterance:
        return self.history.append(
            t_start=turn.t_start,
            t_end=turn.t_end,
            text_ja=turn.text,
            asr_ms=turn.asr_ms,
            segments=turn.parts,
            vad_wait_ms=turn.vad_wait_ms,
        )

    def _schedule_languages(self, recipients: dict[str, list[str]]) -> list[tuple[str, list[str]]]:
        """同時複数言語で末尾言語が常に最後尾にならないよう開始言語を定期的に回転する。"""
        ordered = sorted(recipients.items())
        if len(ordered) <= 1:
            return ordered
        offset = (self._lang_schedule_cursor // 2) % len(ordered)
        self._lang_schedule_cursor += 1
        return ordered[offset:] + ordered[:offset]

    async def publish(
        self,
        utterance: Utterance,
        *,
        closed_at: float,
        vad_wait_ms: int | None = None,
    ) -> None:
        recipients: dict[str, list[str]] = {}
        for client in self.roster.students():
            if client.lang is not None:
                recipients.setdefault(client.lang, []).append(client.id)
        epoch = self._lesson_epoch
        effective_vad_wait = utterance.vad_wait_ms if vad_wait_ms is None else max(0, vad_wait_ms)
        for lang, ids in self._schedule_languages(recipients):
            await self._enqueue_mt(
                MTJob(
                    utterance,
                    lang,
                    closed_at,
                    tuple(ids),
                    lesson_epoch=epoch,
                    vad_wait_ms=effective_vad_wait,
                )
            )

    async def catch_up_inflight(self, client: Client) -> None:
        """新規参加時に進行中ライブ発話の言語ジョブが未投入なら追補する。"""
        if client.lang is None:
            return
        if self._mt_queue.qsize() >= self._limits.mt_replay_watermark:
            return
        lang = client.lang
        for seq, (utterance, closed_at, vad_wait_ms, epoch) in list(self._inflight_live_meta.items()):
            if epoch != self._lesson_epoch:
                continue
            if lang in self._inflight_live_langs.get(seq, ()):
                continue
            if client.caption_languages.get(seq) == lang:
                continue
            await self._enqueue_mt(
                MTJob(
                    utterance,
                    lang,
                    closed_at,
                    (client.id,),
                    lesson_epoch=epoch,
                    vad_wait_ms=vad_wait_ms,
                )
            )

    def _migrate_owed_refresh(self, client_id: str, refresh: HistoryRefresh) -> None:
        if not refresh.required_seqs:
            return
        owed = deque(u for u in refresh.utterances if u.seq in refresh.required_seqs)
        if owed:
            self._replays[client_id] = owed
            self._mt_idle.clear()
            self._mt_work.set()

    def _drop_history_refreshes(self) -> None:
        for client_id, refresh in self._history_refreshes.items():
            self._migrate_owed_refresh(client_id, refresh)
        self._history_refreshes.clear()

    async def _enqueue_mt(self, job: MTJob) -> None:
        if not job.replay:
            seq = job.utterance.seq
            self._inflight_live_count[seq] = self._inflight_live_count.get(seq, 0) + 1
            self._inflight_live_meta[seq] = (
                job.utterance, job.closed_at, job.vad_wait_ms, job.lesson_epoch,
            )
            self._inflight_live_langs.setdefault(seq, set()).add(job.lang)
        try:
            self._mt_queue.put_nowait(job)
        except asyncio.QueueFull:
            await self._notify_overload(
                "mt_backlog",
                "翻訳が追いつかず字幕が遅れています。少し間を置いて話してください",
            )
            await self._mt_queue.put(job)
        if self._mt_queue.qsize() >= self._limits.mt_replay_watermark:
            self._drop_history_refreshes()
        self._mt_idle.clear()
        self._sync_live_idle()
        self._mt_work.set()

    async def _mt_worker(self) -> None:
        while True:
            await self._mt_work.wait()
            if not self._mt_queue.empty():
                job = self._mt_queue.get_nowait()
                self._live_busy = True
                self._sync_live_idle()
                try:
                    await self._process_mt_job(job)
                finally:
                    if not job.replay and job.lesson_epoch == self._lesson_epoch:
                        seq = job.utterance.seq
                        remaining_count = self._inflight_live_count.get(seq, 0) - 1
                        if remaining_count <= 0:
                            self._inflight_live_count.pop(seq, None)
                            self._inflight_live_meta.pop(seq, None)
                            self._inflight_live_langs.pop(seq, None)
                        else:
                            self._inflight_live_count[seq] = remaining_count
                    self._mt_queue.task_done()
                    self._live_busy = False
                    self._sync_live_idle()
            elif self._replays:
                client_id, remaining = self._replays.popitem(last=False)
                client = self.roster.get(client_id)
                if client is not None and client.lang is not None:
                    utterance = remaining.popleft()
                    if remaining:
                        self._replays[client_id] = remaining
                    await self._process_mt_job(MTJob(
                        utterance, client.lang, 0, (client_id,), replay=True,
                        lesson_epoch=self._lesson_epoch,
                    ))
                await asyncio.sleep(0)
            elif self._history_refreshes:
                await self._refresh_one_caption()
                await asyncio.sleep(0)
            else:
                self._mt_work.clear()
                self._mt_idle.set()
                self._sync_live_idle()

    def _prepare_mt_text(self, text_ja: str) -> str:
        return strip_fillers_for_mt(text_ja) if self._filler_removal else text_ja

    def _context_for(self, utterance: Utterance) -> tuple[str, ...]:
        if self._context_utterances <= 0 or not self._mt_accepts_context:
            return ()
        preceding = self.history.before(utterance.seq, limit=self._context_utterances)
        return tuple(self._prepare_mt_text(entry.text_ja) for entry in preceding)

    def _prepared_mt_input(
        self, utterance: Utterance, epoch: int,
    ) -> tuple[str, tuple[str, ...], str]:
        """同一発話を 2〜3 言語へ翻訳する際のフィラー除去・文脈構築・ハッシュを1回にまとめる。"""
        cached = self._prepared_mt_cache
        if cached is not None and cached[0] == epoch and cached[1] == utterance.seq:
            return cached[2], cached[3], cached[4]
        mt_text = self._prepare_mt_text(utterance.text_ja)
        context = self._context_for(utterance)
        context_hash = hash_context(context)
        self._prepared_mt_cache = (epoch, utterance.seq, mt_text, context, context_hash)
        return mt_text, context, context_hash

    def _cache_key(
        self,
        text_ja: str,
        lang: str,
        context: tuple[str, ...] = (),
        *,
        context_hash: str | None = None,
    ) -> CacheKey:
        return CacheKey(
            source_text=normalize_source_for_cache(text_ja),
            source_lang=_SOURCE_LANG,
            target_lang=lang,
            engine=self._mt_engine_name,
            model_version=self._mt_model_version,
            context_hash=hash_context(context) if context_hash is None else context_hash,
            glossary_hash=self._glossary_hash,
        )

    def _translation_from_cache(
        self,
        utterance: Utterance,
        lang: str,
        mt_text: str,
        context: tuple[str, ...],
        *,
        context_hash: str | None = None,
    ) -> Translation | None:
        """発話をまたぐキャッシュを引く（#26 B-4）。

        **推論スレッドへ渡す前**に引くのが要点。エンジン側をラップして
        キャッシュすると、ヒットしても単一スレッドExecutorで実行中の推論
        （1件 570〜850ms）の後ろに並んでしまい、「Hy-MT2 の前に置く」意味が消える。
        """
        cached = self._mt_cache.get(
            self._cache_key(mt_text, lang, context, context_hash=context_hash)
        )
        if cached is None:
            return None
        # mt_ms=0 は「推論していない」の意味。遅延の内訳（#30）でヒットが
        # 推論時間として数えられないようにする
        translation = Translation(
            lang=lang, text=cached, engine=self._mt_engine_name, mt_ms=0
        )
        utterance.translations[lang] = translation
        self._notify_translation(utterance, lang)
        return translation

    async def _translate(
        self, utterance: Utterance, lang: str, *, expected_epoch: int | None = None
    ) -> Translation | None:
        epoch = self._lesson_epoch if expected_epoch is None else expected_epoch
        if epoch != self._lesson_epoch:
            return None
        translation = utterance.translations.get(lang)
        if translation is not None:  # 再接続復元ジョブは翻訳済みのことがある
            return translation
        mt_text, context, context_hash = self._prepared_mt_input(utterance, epoch)
        translation = self._translation_from_cache(
            utterance, lang, mt_text, context, context_hash=context_hash,
        )
        if translation is None:
            # 呼んだ時点で数える（#32）。キャッシュヒットも復元済みの再送もここへ
            # 来ないので、これが「Hy-MT2 を叩いた回数」そのものになる
            self._calls += 1
            translate_fn: Callable[..., str] = self._mt.translate
            operation: Callable[[], str] = (
                partial(translate_fn, mt_text, lang, context)
                if (self._mt_accepts_context and context)
                else partial(translate_fn, mt_text, lang)
            )
            outcome = await self._mt_runner.run(
                operation,
                timeout=self._limits.mt_timeout_s,
            )
            if isinstance(outcome, InferenceTimedOut):
                logger.error(
                    "翻訳が %.0f 秒で返らないため諦めます; lang=%s seq=%s",
                    self._limits.mt_timeout_s,
                    lang,
                    utterance.seq,
                )
                await self._notify_overload("mt_timeout", "翻訳が応答しません。日本語の原文を表示しました")
                return None
            if isinstance(outcome, InferenceFailed):
                if isinstance(outcome.error, TranslationModelError):
                    logger.error("翻訳に失敗: %s", outcome.error)
                else:
                    logger.error("MT failed; lang=%s seq=%s", lang, utterance.seq, exc_info=outcome.error)
                return None
            text = outcome.value
            mt_ms = outcome.elapsed_ms
            # 遅延の内訳（#30）。**実際に推論したときだけ**数える。キャッシュヒットを
            # 母数に入れると（実測ヒット率 27.8%）中央値が 0 へ引っ張られ、
            # 「翻訳は速い」と誤読させる。節約ぶんは mt_cache_hit_rate が別に表す。
            # 再接続復元ジョブの推論は数える（`_delay_samples` と違い実CPU費用そのもの）
            self._mt_ms_samples.append(mt_ms)
            if not text.strip():
                logger.error("翻訳が空です（lang=%s seq=%s）", lang, utterance.seq)
                return None
            translation = Translation(
                lang=lang,
                text=text,
                engine=self._mt_engine_name,
                mt_ms=mt_ms,
            )
            if epoch != self._lesson_epoch:
                return None
            self._mt_cache.put(
                self._cache_key(mt_text, lang, context, context_hash=context_hash), text
            )
            utterance.translations[lang] = translation
            self._notify_translation(utterance, lang)
        return translation

    async def _process_mt_job(self, job: MTJob) -> None:
        if job.lesson_epoch != self._lesson_epoch:
            return
        pending = list(job.recipient_ids)
        lang = job.lang
        attempted: set[str] = set()
        previewed: set[str] = set()
        while True:
            if job.lesson_epoch != self._lesson_epoch:
                return
            attempted.add(lang)
            translation = await self._translate(job.utterance, lang, expected_epoch=job.lesson_epoch)
            if job.lesson_epoch != self._lesson_epoch:
                return
            delay_ms = 0 if job.replay else max(0, int((time.monotonic() - job.closed_at) * 1000))
            if translation is not None and lang == job.lang and not job.replay:
                self._delay_samples.append(delay_ms)
                self._vad_wait_samples.append(job.vad_wait_ms)
                self._e2e_delay_samples.append(delay_ms + job.vad_wait_ms)
                self._delay_by_lang.setdefault(lang, LatencySamples()).append(delay_ms)

            targets = list(pending)
            if not job.replay:
                seen = set(targets)
                for student in self.roster.students():
                    if student.lang == lang and student.id not in seen:
                        targets.append(student.id)
                        seen.add(student.id)

            remaining: list[str] = []
            next_lang = None
            captions: dict[str, OutgoingPayload] = {}
            fallbacks: dict[str, OutgoingPayload] = {}
            for client_id in targets:
                client = self.roster.get(client_id)
                if client is None or client.lang is None:
                    continue
                selected = client.lang
                if client.caption_languages.get(job.utterance.seq) == selected:
                    continue
                translated = job.utterance.translations.get(selected)
                if translated is not None:
                    if selected not in captions:
                        captions[selected] = encode_payload(
                            _caption_payload(job.utterance, translated, delay_ms)
                        )
                    if self.roster.send(client, captions[selected]):
                        self._remember_caption(client, job.utterance.seq, selected)
                    if not job.replay and selected not in previewed:
                        previewed.add(selected)
                        self.roster.send_teacher(
                            _translation_preview_payload(
                                job.utterance, selected, translated.text, untranslated=False,
                            ),
                            drop_if_full=True,
                        )
                elif selected not in attempted:
                    remaining.append(client_id)
                    if next_lang is None:
                        next_lang = selected
                elif selected in attempted:
                    if selected not in fallbacks:
                        fallbacks[selected] = encode_payload(
                            _fallback_caption_payload(job.utterance, selected, delay_ms)
                        )
                    self.roster.send(client, fallbacks[selected])
                    if not job.replay and selected not in previewed:
                        previewed.add(selected)
                        self.roster.send_teacher(
                            _translation_preview_payload(
                                job.utterance, selected, job.utterance.text_ja, untranslated=True,
                            ),
                            drop_if_full=True,
                        )
            if next_lang is None:
                return
            lang = next_lang
            pending = remaining

    def _remember_caption(self, client: Client, seq: int, lang: str) -> None:
        if len(client.caption_languages) >= self._caption_receipt_limit:
            client.caption_languages = {
                seq: lang for seq, lang in client.caption_languages.items()
                if seq >= self.history.history_from
            }
        if seq >= self.history.history_from:
            client.caption_languages[seq] = lang

    def set_language(self, client: Client, lang: str) -> None:
        if client.lang == lang:
            return
        client.lang = lang
        client.caption_languages.clear()
        pending_replay = self._replays.pop(client.id, None)
        prev_refresh = self._history_refreshes.pop(client.id, None)
        required_seqs: set[int] = set()
        if pending_replay is not None:
            required_seqs.update(u.seq for u in pending_replay)
        if prev_refresh is not None and prev_refresh.required_seqs:
            required_seqs.update(
                u.seq for u in prev_refresh.utterances if u.seq in prev_refresh.required_seqs
            )
        if self._mt_queue.qsize() >= self._limits.mt_replay_watermark:
            if required_seqs:
                owed = deque(u for u in self.history.since(0) if u.seq in required_seqs)
                if owed:
                    self._replays[client.id] = owed
            return
        utterances = deque(self.history.since(0))
        if utterances:
            self._history_refreshes[client.id] = HistoryRefresh(lang, utterances, required_seqs)
            self._mt_idle.clear()
            self._mt_work.set()

    def cancel_history(self, client: Client) -> None:
        self._replays.pop(client.id, None)
        self._history_refreshes.pop(client.id, None)

    async def _refresh_one_caption(self) -> None:
        client_id = next(iter(self._history_refreshes))
        refresh = self._history_refreshes[client_id]
        client = self.roster.get(client_id)
        if client is None:
            del self._history_refreshes[client_id]
            return

        epoch = self._lesson_epoch
        utterance = refresh.utterances[0]
        required = utterance.seq in refresh.required_seqs
        if client.caption_languages.get(utterance.seq) != refresh.lang:
            translation = await self._translate(utterance, refresh.lang, expected_epoch=epoch)
            if epoch != self._lesson_epoch or self._history_refreshes.get(client_id) is not refresh:
                return
            if not self.roster.contains(client):
                del self._history_refreshes[client_id]
                return
            if translation is not None:
                caption = encode_payload(_caption_payload(utterance, translation, delay_ms=0))
                if not self.roster.send(client, caption, drop_if_full=not required):
                    if not required:
                        self._migrate_owed_refresh(client_id, refresh)
                    del self._history_refreshes[client_id]
                    return
                self._remember_caption(client, utterance.seq, refresh.lang)
            else:
                fallback = encode_payload(
                    _fallback_caption_payload(utterance, refresh.lang, delay_ms=0)
                )
                if not self.roster.send(client, fallback, drop_if_full=not required):
                    if not required:
                        self._migrate_owed_refresh(client_id, refresh)
                    del self._history_refreshes[client_id]
                    return
        refresh.utterances.popleft()
        refresh.required_seqs.discard(utterance.seq)
        if not refresh.utterances:
            del self._history_refreshes[client_id]
        else:
            self._history_refreshes.move_to_end(client_id)

    async def replay_history(self, client: Client, last_seq: int) -> None:
        """再参加時の差分を接続ごとに履歴保持数まで確保し、ライブの合間に1件ずつ配信する。"""
        if client.lang is None:
            return
        missing = self.history.since(last_seq)
        if not missing:
            return
        if self._mt_queue.qsize() + len(self._replays) >= self._limits.mt_replay_watermark:
            await self.roster.retry(client)
            return
        self._replays[client.id] = deque(missing)
        self._mt_idle.clear()
        self._mt_work.set()
