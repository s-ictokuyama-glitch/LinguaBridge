"""配布検査の先生・英語・中国語 WebSocket の受信例。"""
import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import wave

import pytest

from scripts import qa_package_smoke as smoke


@pytest.fixture
def messages():
    first = {"type": "asr_final", "seq": 1, "ja": "教科書を開きます。"}
    second = {"type": "asr_final", "seq": 2, "ja": "質問はありますか。"}
    idle = {"type": "stats", "queue_depth": 0, "audio_queue_seconds": 0, "mt_queue_depth": 0, "live_pending": False}
    return {
        "teacher": [
            first, {"type": "session", "state": "paused"},
            {**idle, "audio_queue_seconds": 1.5}, second, idle,
        ],
        "en": [
            {**first, "type": "caption", "lang": "en", "text": "Open your textbook."},
            {**second, "type": "caption", "lang": "en", "text": "Any questions?"},
        ],
        "zh": [
            {**first, "type": "caption", "lang": "zh", "text": "打开课本。"},
            {**second, "type": "caption", "lang": "zh", "text": "有问题吗？"},
        ],
    }


@pytest.fixture
def check(tmp_path, monkeypatch):
    import websockets

    wav = tmp_path / "audio.wav"
    with wave.open(str(wav), "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(bytes(3200))
    monkeypatch.setattr(smoke, "probe_server", lambda *a, **kw: (200, b'{"teacher_code":"test"}'))
    monkeypatch.setattr(smoke, "owned_server_port", lambda *a: 12345)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    def run(messages):
        roles = iter(("teacher", "en", "zh"))

        @asynccontextmanager
        async def connect(*args, **kwargs):
            stream = [
                {"type": "joined", "join_code": "test", "seq_head": 0},
                {"type": "session", "state": "live"},
                *messages[next(roles)],
                {"type": "session", "state": "ended"},
            ]
            yield SimpleNamespace(send=AsyncMock(), recv=AsyncMock(side_effect=list(map(json.dumps, stream))))

        monkeypatch.setattr(websockets, "connect", connect)
        return asyncio.run(smoke._run_live_ws_smoke(
            "http://127.0.0.1:12345", wav, object(), expected_utterances=2, timeout_s=3,
        ))

    return run


def test_reports_every_utterance_including_late_asr(messages, check):
    report = check(messages)
    assert [row["asr_final"]["seq"] for row in report["utterances"]] == [1, 2]
    assert report["utterances"][1]["en_caption"]["text"] == "Any questions?"
    assert report["utterances"][1]["zh_caption"]["text"] == "有问题吗？"
    assert report["asr_final"] == messages["teacher"][0]


@pytest.mark.parametrize(("role", "change"), [
    ("en", {"lang": "zh"}),
    ("zh", {"seq": 3}),
    ("en", {"ja": "別の原文"}),
    ("zh", {"untranslated": True}),
    ("en", {"text": " "}),
    ("zh", {"text": "[zh] 質問はありますか。"}),
    ("teacher", {"audio_frames_rejected": 1}),
    ("teacher", {"asr_dropped_segments": 1}),
])
def test_rejects_invalid_delivery_after_a_valid_caption(messages, check, role, change):
    messages[role][-1].update(change)
    with pytest.raises(RuntimeError):
        check(messages)


def test_missing_second_caption_fails(messages, check):
    messages["zh"].pop()
    with pytest.raises(RuntimeError):
        check(messages)


def test_end_missing_from_all_three_streams_fails_even_with_contiguous_sequences(messages, check):
    for stream in messages.values():
        stream[:] = [message for message in stream if message.get("seq") != 2]
    with pytest.raises(RuntimeError, match="発話数"):
        check(messages)


def test_in_flight_finalization_is_not_zero_work(messages, check):
    messages["teacher"][2].update(audio_queue_seconds=0, live_pending=True)
    report = check(messages)
    assert [row["asr_final"]["seq"] for row in report["utterances"]] == [1, 2]


@pytest.mark.parametrize("count", [None, "0", "-1", "2"])
def test_custom_audio_requires_an_independent_positive_utterance_count(tmp_path, monkeypatch, count):
    args = ["smoke", "--stage-current", "--wav", str(tmp_path / "two.wav")]
    if count is not None:
        args.extend(["--expected-utterances", count])
    run = Mock(return_value={"status": "PASS"})
    monkeypatch.setattr("sys.argv", args)
    monkeypatch.setattr(smoke, "run_smoke", run)
    if count == "2":
        assert smoke.main() == 0
        assert run.call_args.kwargs["expected_utterances"] == 2
    else:
        with pytest.raises(SystemExit) as error:
            smoke.main()
        assert error.value.code == 2
        run.assert_not_called()


def test_a_gap_in_all_three_streams_fails(messages, check):
    for stream in messages.values():
        for message in stream:
            if message.get("seq") == 2:
                message["seq"] = 3
    with pytest.raises(RuntimeError):
        check(messages)


def test_duplicate_caption_fails(messages, check):
    messages["en"].append(messages["en"][-1])
    with pytest.raises(RuntimeError):
        check(messages)


def test_late_inference_error_fails(messages, check):
    messages["teacher"].append({"type": "error", "code": "asr_timeout"})
    with pytest.raises(RuntimeError):
        check(messages)
