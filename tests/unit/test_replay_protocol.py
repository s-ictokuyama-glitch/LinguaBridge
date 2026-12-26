from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import numpy as np
import pytest
import websockets

from scripts import replay_client as replay
from scripts.replay_client import Results, drain_teacher, run_student, run_teacher


JOINED = {
    "type": "joined",
    "seq_head": 0,
    "history_from": 1,
    "languages": [{"code": "en", "label": "English"}],
    "session_state": "idle",
}
STATS = {
    "type": "stats",
    "students": 1,
    "langs": {"en": 1},
    "queue_depth": 2,
    "median_delay_ms": 123,
}


def caption(seq: int, delay_ms: int = 123) -> dict:
    return {
        "type": "caption",
        "seq": seq,
        "ja": "こんにちは",
        "text": "Hello",
        "lang": "en",
        "delay_ms": delay_ms,
    }


class Socket:
    def __init__(self, messages: list[str | bytes | dict], *, stop: asyncio.Event | None = None):
        self.messages = iter(messages)
        self.stop = stop
        self.sent: list[tuple[dict | bytes, int]] = []
        self.received = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.recv()

    async def recv(self):
        try:
            message = next(self.messages)
        except StopIteration:
            if self.stop is not None:
                self.stop.set()
            raise StopAsyncIteration
        self.received += 1
        return json.dumps(message) if isinstance(message, dict) else message

    async def send(self, raw):
        self.sent.append((json.loads(raw) if isinstance(raw, str) else raw, self.received))


def connect_sockets(monkeypatch, *sockets: Socket) -> list[Socket]:
    remaining = iter(sockets)
    connected = []

    def connect(*args, **kwargs):
        ws = next(remaining)
        connected.append(ws)
        return ws

    monkeypatch.setattr(websockets, "connect", connect)
    return connected


def test_teacher_records_partial_final_stats_and_error() -> None:
    results = Results()
    ws = Socket([
        {"type": "turn.partial", "turn_id": 5, "revision": 1, "ja": "こん"},
        {"type": "turn.partial", "turn_id": 5, "revision": 2, "ja": "こんにちは"},
        {"type": "asr_final", "turn_id": 5, "seq": 1, "ja": "こんにちは", "asr_ms": 4},
        {"type": "asr_final", "seq": 2, "ja": "次", "asr_ms": 5},
        {**STATS, "tasks": 9, "asr_calls": 2, "mt_cache_hits": 3},
        {"type": "error", "code": "mic_silent", "message": "silent"},
        {"type": "error", "code": "mic_silent", "message": "silent"},
        {"type": "session", "state": "ended"},
    ])

    asyncio.run(drain_teacher(ws, results))

    assert results.partials == {5: ["こん", "こんにちは"]}
    assert results.finals == {5: "こんにちは", 0: "次"}
    assert results.published_seqs == {1, 2}
    assert results.first_partial_at is not None
    assert results.first_final_at is not None
    assert results.partial_at[5] <= results.final_at[5]
    assert results.stats_samples[0]["asr_calls"] == 2
    assert results.stats_samples[0]["mt_cache_hits"] == 3
    assert results.tasks == [9.0]
    assert results.notices == {"mic_silent": 2}
    assert results.errors == []


def test_teacher_keeps_legacy_stats_defaults_and_report_shape() -> None:
    results = Results()

    asyncio.run(drain_teacher(Socket([json.dumps(STATS).encode()]), results))

    sample = results.stats_samples[0]
    expected = {
        "queue_depth": 2,
        "median_delay_ms": 123,
        "audio_queue_seconds": 0.0,
        "mt_queue_depth": 0,
        "overloaded": False,
        "mt_cache_hit_rate": 0.0,
        "mt_cache_hits": 0,
        "mt_cache_size": 0,
        "asr_calls": 0,
        "asr_partial_calls": 0,
        "mt_calls": 0,
        "audio_frames_rejected": 0,
        "asr_dropped_segments": 0,
        "asr_dropped_seconds": 0.0,
        "tasks": 0,
    }
    assert {key: sample[key] for key in expected} == expected
    assert results.tasks == []
    assert results.dropped_audio().segments == 0


INVALID_MESSAGES = [
    "not json",
    b"{",
    {"type": "unexpected"},
    {"type": "caption", "seq": 1},
    {"type": "error", "code": "unexpected", "message": "bad"},
]


@pytest.mark.parametrize("invalid", INVALID_MESSAGES)
def test_teacher_reports_invalid_stream_message(invalid) -> None:
    results = Results()

    asyncio.run(drain_teacher(Socket([invalid]), results))

    assert len(results.errors) == 1
    assert results.errors[0].startswith("teacher protocol error: invalid server message:")
    assert results.captions == {}


def test_teacher_waits_for_joined_before_starting(monkeypatch) -> None:
    ws = Socket([STATS, {"type": "speaking", "on": False}, JOINED])
    connect_sockets(monkeypatch, ws)
    results = Results()

    asyncio.run(run_teacher(8100, "1234", np.array([], dtype=np.int16), results))

    assert ws.sent[1] == ({"type": "control", "action": "start"}, 3)
    assert ws.sent[2][0] == {"type": "control", "action": "end"}
    assert len(results.stats_samples) == 1
    assert results.errors == []


@pytest.mark.parametrize("invalid", INVALID_MESSAGES)
def test_teacher_reports_invalid_join_response_without_sending_audio(monkeypatch, invalid) -> None:
    ws = Socket([invalid])
    connect_sockets(monkeypatch, ws)
    results = Results()

    asyncio.run(run_teacher(8100, "1234", np.zeros(1600, dtype=np.int16), results))

    assert len(ws.sent) == 1
    assert results.audio_started_at is None
    assert results.errors[0].startswith("teacher protocol error: invalid server message:")


def test_teacher_reports_join_rejection_without_starting(monkeypatch) -> None:
    ws = Socket([{"type": "join_rejected", "reason": "bad_code"}])
    connect_sockets(monkeypatch, ws)
    results = Results()

    asyncio.run(run_teacher(8100, "1234", np.zeros(1600, dtype=np.int16), results))

    assert len(ws.sent) == 1
    assert results.errors == ["teacher: join_rejected bad_code"]


@pytest.mark.parametrize("invalid", INVALID_MESSAGES)
def test_student_reports_invalid_message_without_retrying(monkeypatch, invalid) -> None:
    connected = connect_sockets(monkeypatch, Socket([JOINED, invalid]))
    results = Results()

    asyncio.run(run_student(8100, "1234", "en", results, "s1"))

    assert len(connected) == 1
    assert len(results.errors) == 1
    assert results.errors[0].startswith("student en protocol error: invalid server message:")
    assert results.live_ws == {}


@pytest.fixture
def lesson():
    results = Results(
        audio_started_at=1.0, measurement_seconds=30, ran_seconds=35,
        measurement_students=1, measurement_langs={"en": 1},
        audio_bytes_planned=960_000, audio_bytes_sent=960_000,
        published_seqs={1, 2}, student_seqs={"s1": {1, 2}}, student_langs={"s1": "en"},
    )
    results.resource_samples = [
        {"at_s": t, "rss_mb": 512, "threads": 5, "handles": 20, "cpu_percent": 50.0}
        for t in range(2, 36, 2)
    ]
    asyncio.run(drain_teacher(Socket([
        {"type": "session", "state": "ended"}, {**STATS, "queue_depth": 0},
    ]), results))
    sample = results.stats_samples[0]
    results.stats_samples = [{**sample, "at_s": t} for t in range(2, 36, 2)]
    results.record_caption(caption(1))
    return results


def replay_report(tmp_path, monkeypatch, results, *, config_langs=None):
    requested = ["en"] if config_langs is None else None
    args = SimpleNamespace(
        port=21512, minutes=0.5, students=1, langs=requested, audio=None, drain_seconds=5,
        out_dir=tmp_path,
    )
    cfg = replay.write_config(
        "fake", args.port, tmp_path, langs=config_langs or requested, base_config=replay.AppConfig(),
    )
    monkeypatch.setattr(replay, "recheck_performance_run_state", lambda _: None)
    monkeypatch.setattr(replay.subprocess, "Popen", lambda *a, **kw: object())
    monkeypatch.setattr(replay, "wait_ready", lambda *_: None)
    monkeypatch.setattr(replay, "fetch_codes", lambda _: replay.JoinCodes("1234", "123456"))
    monkeypatch.setattr(replay, "build_stream", lambda *_: np.zeros(480_000, dtype=np.int16))
    monkeypatch.setattr(replay, "_terminate_tree", lambda _: None)

    async def drive(port, codes, pcm, students, drain_s, proc, langs, disconnect):
        assert langs == (config_langs or requested)
        return results

    monkeypatch.setattr(replay, "_drive", drive)
    return replay.run_engine_test("fake", args, tmp_path, cfg, source_manifest=tmp_path / "mock")


def test_replay_uses_configured_languages_when_cli_omits_them(tmp_path, monkeypatch, lesson):
    lesson.record_caption(caption(2))
    report = replay_report(tmp_path, monkeypatch, lesson, config_langs=["en", "vi", "zh"])
    assert report["langs"] == ["en", "vi", "zh"]


@pytest.mark.parametrize("requested", [None, ["zh"], ["vi", "zh", "en"], ["zh", "ko"]])
def test_replay_language_selection_keeps_the_lessons_translation_prompt(tmp_path, requested):
    from server.config import Language, load_config
    from server.mt.languages import resolve_hymt_lang_labels

    source = replay.AppConfig(languages=[
        Language(code="en", label="英語"),
        Language(code="zh", label="繁體中文", prompt_name="Traditional Chinese"),
        Language(code="vi", label="ベトナム語"),
    ])
    before = source.model_dump()
    path = replay.write_config("hy-mt2", 21512, tmp_path, langs=requested, base_config=source)
    effective = load_config(path)
    assert effective.language_codes == (requested or source.language_codes)
    assert resolve_hymt_lang_labels(effective.languages)["zh"] == "Traditional Chinese"
    expected = {item.code: item for item in source.languages}
    for lang in effective.languages:
        assert lang == expected.get(lang.code, Language(code=lang.code, label=lang.code))
    assert source.model_dump() == before


@pytest.mark.parametrize("observed", [False, True])
def test_markdown_distinguishes_measured_values_from_missing_data(tmp_path, monkeypatch, lesson, observed):
    lesson.record_caption(caption(2))
    if not observed:
        lesson.stats_samples.clear()
    report = replay_report(tmp_path, monkeypatch, lesson)
    system = dict(date="2030-01-01", cpu="test", cores=4, threads=8, ram_gb=8, os="test")

    markdown = replay.build_report([report], system)

    assert ("容量0件" in markdown) is observed
    assert "端末での表示は未計測" in markdown
    assert "`limits.asr_queue_seconds`(30s)" not in markdown


@pytest.mark.parametrize("untranslated", [False, True])
def test_replay_report_needs_every_translation(tmp_path, monkeypatch, lesson, untranslated):
    second = caption(2)
    if untranslated:
        second.update(text=second["ja"], untranslated=True)
    lesson.record_caption(second)

    report = replay_report(tmp_path, monkeypatch, lesson)

    assert report["verdict"]["passed"] is not untranslated
    assert report["captions"] == report["latency"]["count"] == (1 if untranslated else 2)
    assert report["restore"]["gaps"] == 0
    if untranslated:
        assert report["untranslated_by_lang"] == {"en": 1}
        assert report["errors"]


@pytest.mark.parametrize("during_own_disconnect", [False, True])
def test_replay_checks_old_losses_against_the_students_own_disconnect(
    tmp_path, monkeypatch, lesson, during_own_disconnect,
):
    lesson.published_seqs = set(range(1, 53))
    lesson.student_seqs["s1"] = lesson.published_seqs - {2}
    for seq in range(3, 53):
        lesson.record_caption(caption(seq))
    if during_own_disconnect:
        lesson.injection_events.append({
            "student": "s1", "published_head_at_close": 1, "beyond_history_seqs": [2],
            "close_succeeded": True, "joined": True, "restore_complete": True,
        })

    report = replay_report(tmp_path, monkeypatch, lesson)

    assert report["restore"]["gaps"] == 0
    assert report["verdict"]["passed"] is during_own_disconnect


@pytest.mark.parametrize("problem", ["no_final", "gap", "extra_caption", "duplicate_final"])
def test_replay_checks_student_sequences_against_teacher_finals(
    tmp_path, monkeypatch, lesson, problem,
):
    if problem == "no_final":
        lesson.published_seqs.clear()
    elif problem == "gap":
        lesson.published_seqs = {1, 3}
        lesson.student_seqs["s1"] = {1, 3}
    elif problem == "extra_caption":
        lesson.student_seqs["s1"].add(3)
    else:
        final = {"type": "asr_final", "seq": 2, "ja": "こんにちは", "asr_ms": 10}
        asyncio.run(drain_teacher(Socket([final]), lesson))
    for seq in lesson.student_seqs["s1"]:
        lesson.record_caption(caption(seq))

    report = replay_report(tmp_path, monkeypatch, lesson)

    assert not report["verdict"]["passed"]
    assert report["errors"]


@pytest.mark.parametrize("case", ["lost", "before_audio", "stale", "thinned"])
def test_replay_requires_cumulative_stats_after_audio(tmp_path, monkeypatch, lesson, case):
    lesson.record_caption(caption(2))
    if case == "lost":
        lesson.stats_samples.clear()
    elif case == "before_audio":
        joining = Results()
        asyncio.run(drain_teacher(Socket([STATS]), joining))
        lesson.stats_samples = joining.stats_samples
    elif case == "stale":
        lesson.stats_samples = lesson.stats_samples[:4]
    else:
        lesson.stats_samples = [lesson.stats_samples[-1]]

    report = replay_report(tmp_path, monkeypatch, lesson)

    assert report["verdict"]["passed"] is (case == "thinned")
    if case != "thinned":
        assert report["errors"]


@pytest.mark.parametrize("unfinished", [
    {"queue_depth": 1},
    {"audio_queue_seconds": 8.4, "asr_active_seconds": 8.4},
    {"asr_wait_seconds": 0.4},
    {"mt_queue_depth": 1},
    {"live_pending": True},
])
def test_replay_requires_the_last_sample_to_be_drained(tmp_path, monkeypatch, lesson, unfinished):
    lesson.record_caption(caption(2))
    idle = {**STATS, "queue_depth": 0}
    asyncio.run(drain_teacher(Socket([{**idle, **unfinished}]), lesson))
    lesson.stats_samples[-1]["at_s"] = 34.5
    failed = replay_report(tmp_path, monkeypatch, lesson)
    assert not failed["verdict"]["passed"]
    assert failed["errors"]
    asyncio.run(drain_teacher(Socket([idle]), lesson))
    lesson.stats_samples[-1]["at_s"] = 35
    assert replay_report(tmp_path, monkeypatch, lesson)["verdict"]["passed"]


@pytest.mark.parametrize("last", [
    {"type": "session", "state": "live"},
    {"type": "session", "state": "ended"},
    {"type": "inference_status", "state": "repreparing"},
])
def test_replay_requires_fresh_stats_after_end_and_preparation(tmp_path, monkeypatch, lesson, last):
    lesson.record_caption(caption(2))
    asyncio.run(drain_teacher(Socket([last]), lesson))
    failed = replay_report(tmp_path, monkeypatch, lesson)
    assert not failed["verdict"]["passed"]
    assert failed["errors"]
    asyncio.run(drain_teacher(Socket([
        {"type": "session", "state": "ended"},
        {"type": "inference_status", "state": "ready"},
        {**STATS, "queue_depth": 0},
    ]), lesson))
    lesson.stats_samples[-1]["at_s"] = 35
    assert replay_report(tmp_path, monkeypatch, lesson)["verdict"]["passed"]


@pytest.mark.parametrize("code", ["audio_dropped", "asr_timeout", "mt_timeout", "mic_silent"])
def test_replay_counts_loss_notices_even_with_zero_final_counters(
    tmp_path, monkeypatch, lesson, code,
):
    lesson.record_caption(caption(2))
    asyncio.run(drain_teacher(Socket([{"type": "error", "code": code, "message": "notice"}]), lesson))
    report = replay_report(tmp_path, monkeypatch, lesson)
    assert report["verdict"]["passed"] is (code == "mic_silent")


def test_replay_does_not_erase_observed_loss_when_counters_reset(tmp_path, monkeypatch, lesson):
    lesson.record_caption(caption(2))
    lesson.stats_samples[1].update(
        asr_dropped_segments=1, asr_dropped_seconds=0.7, audio_frames_rejected=2,
    )
    report = replay_report(tmp_path, monkeypatch, lesson)
    assert not report["verdict"]["passed"]
    assert report["dropped"]["segments"] == 1
    assert report["dropped"]["seconds"] == 0.7
    assert report["dropped"]["frames_rejected"] == 2


def receive_captions(monkeypatch, results, *messages, sid="s1", seq_head=0):
    results.stop.clear()
    joined = {**JOINED, "seq_head": seq_head}
    connect_sockets(monkeypatch, Socket([joined, *messages], stop=results.stop))
    asyncio.run(run_student(8100, "1234", "en", results, sid))


def test_untranslated_delivery_does_not_measure_translation_latency(monkeypatch) -> None:
    fallback = {**caption(1), "text": "こんにちは", "untranslated": True}
    results = Results(audio_started_at=1.0)
    receive_captions(monkeypatch, results, fallback)

    assert results.student_seqs == {"s1": {1}}
    assert results.captions == {}
    assert results.first_caption_s is None
    assert results.lat_samples == []
    assert results.untranslated_by_lang == {"en": 1}


@pytest.mark.parametrize("invalid", [
    {**caption(2), "lang": "zh"},
    {**caption(2), "text": " "},
    caption(2, delay_ms=-1),
    caption(1),
])
def test_student_rejects_invalid_or_duplicate_live_captions(monkeypatch, invalid):
    results = Results(audio_started_at=1.0)
    receive_captions(monkeypatch, results, caption(1), invalid)
    assert results.errors
    assert results.student_seqs == {"s1": {1}}
    assert results.captions == {(1, "en"): 123}


def test_recovered_captions_restore_delivery_without_zeroing_live_latency(monkeypatch):
    results = Results(audio_started_at=1.0)
    receive_captions(monkeypatch, results, caption(1, delay_ms=0), seq_head=1)
    assert results.student_seqs == {"s1": {1}}
    assert results.captions == {}
    assert results.first_caption_s is None

    receive_captions(monkeypatch, results, caption(1), sid="s2")
    receive_captions(monkeypatch, results, caption(1), sid="s3")
    assert results.captions == {(1, "en"): 123}
    assert len(results.lat_samples) == 1
    assert results.errors == []


def test_repeated_history_caption_on_the_same_connection_is_a_duplicate(monkeypatch):
    results = Results()
    receive_captions(monkeypatch, results, caption(1, 0), caption(1, 0), seq_head=1)

    assert results.errors
    assert results.student_seqs == {"s1": {1}}
    assert results.captions == {}


def test_untranslated_replay_is_not_hidden_by_a_previous_translation(monkeypatch):
    results = Results()
    receive_captions(monkeypatch, results, caption(1))
    fallback = {**caption(1, 0), "text": "こんにちは", "untranslated": True}
    receive_captions(monkeypatch, results, fallback, seq_head=1)

    assert results.errors
    assert results.untranslated_by_lang == {"en": 1}
    assert results.captions == {(1, "en"): 123}


async def no_backoff(seconds):
    pass


def test_student_requests_history_when_disconnected_before_first_caption(monkeypatch):
    results = Results()
    first = Socket([JOINED])
    second = Socket([{**JOINED, "seq_head": 1}, caption(1, 0)], stop=results.stop)
    connect_sockets(monkeypatch, first, second)

    monkeypatch.setattr(asyncio, "sleep", no_backoff)
    asyncio.run(run_student(8100, "1234", "en", results, "s1"))

    assert "last_seq" not in first.sent[0][0]
    assert second.sent[0][0].get("last_seq") == 0
    assert results.student_seqs == {"s1": {1}}
    assert results.errors == []


def test_student_records_captions_and_rejoins_with_highest_seq(monkeypatch) -> None:
    first = Socket([JOINED, caption(4), caption(2)])
    second = Socket([
        {**JOINED, "seq_head": 4},
        caption(4, delay_ms=0),
        {"type": "join_rejected", "reason": "full"},
    ])
    connected = connect_sockets(monkeypatch, first, second)

    monkeypatch.setattr(asyncio, "sleep", no_backoff)
    results = Results()

    asyncio.run(run_student(8100, "1234", "en", results, "s1"))

    assert len(connected) == 2
    assert "last_seq" not in first.sent[0][0]
    assert second.sent[0][0]["last_seq"] == 4
    assert results.student_seqs == {"s1": {2, 4}}
    assert results.student_langs == {"s1": "en"}
    assert results.captions == {(4, "en"): 123, (2, "en"): 123}
    assert results.first_caption_at is not None
    assert results.disconnects == 1
    assert results.errors == ["student en: join_rejected full"]
    assert results.live_ws == {}


@pytest.mark.parametrize("reason", ["bad_code", "bad_lang", "rate_limited", "full"])
def test_student_records_join_rejection_without_retrying(monkeypatch, reason) -> None:
    connected = connect_sockets(monkeypatch, Socket([{"type": "join_rejected", "reason": reason}]))
    results = Results()

    asyncio.run(run_student(8100, "1234", "en", results, "s1"))

    assert len(connected) == 1
    assert results.errors == [f"student en: join_rejected {reason}"]
    assert results.disconnects == 0
    assert results.reconnect_failures == 0
    assert results.live_ws == {}


def test_record_caption_still_accepts_existing_dict_callers() -> None:
    results = Results()

    results.record_caption({"seq": 1, "lang": "en", "delay_ms": 12})

    assert results.captions == {(1, "en"): 12}
