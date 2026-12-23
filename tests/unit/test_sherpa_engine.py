"""SherpaOnnxEngine のモデル非依存な単体テスト（イシュー#28）。

実モデルを使う検証は tests/integration/test_real_asr.py 側にある。
ここで守りたいのは「モデルが無いときにクラウドへ逃げない」ことと、
**#28 の実測で精度を支配すると分かったリードインが実際に足されている**こと。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from server.asr.sherpa_engine import (
    DECODER_FILE,
    DECODER_INT8_FILE,
    ENCODER_FILE,
    JOINER_FILE,
    TOKENS_FILE,
    SAMPLE_RATE,
    SherpaOnnxEngine,
)
from server.config import AsrConfig, SherpaConfig


def make_model_dir(tmp_path: Path, *, files: tuple[str, ...] | None = None) -> Path:
    model_dir = tmp_path / "reazonspeech-k2-v2"
    model_dir.mkdir()
    for name in files if files is not None else (ENCODER_FILE, DECODER_FILE, JOINER_FILE, TOKENS_FILE):
        (model_dir / name).write_bytes(b"stub")
    return model_dir


class TestFailClosed:
    """モデルが無いときは必ず失敗する。自動ダウンロードもクラウドfallbackもしない。"""

    def test_missing_directory_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            SherpaOnnxEngine(tmp_path / "not-there")

    def test_missing_file_is_named_in_the_error(self, tmp_path: Path) -> None:
        model_dir = make_model_dir(tmp_path, files=(ENCODER_FILE, DECODER_FILE, TOKENS_FILE))
        with pytest.raises(FileNotFoundError, match=JOINER_FILE):
            SherpaOnnxEngine(model_dir)

    def test_int8_decoder_requires_the_int8_file(self, tmp_path: Path) -> None:
        """全int8 構成を選んだら fp32 の decoder があっても足りない。"""
        model_dir = make_model_dir(tmp_path)  # fp32 decoder だけがある
        with pytest.raises(FileNotFoundError, match=DECODER_INT8_FILE):
            SherpaOnnxEngine(model_dir, int8_decoder=True)


class TestLeadIn:
    """#28 実測: 発話がいきなり始まると encoder が冒頭を落とす（CER 19.70% → 3.48%）。

    上流の `vad.pre_roll_ms` に依存せず、このエンジン自身が足していることを確かめる。
    """

    def test_lead_in_is_prepended_to_the_audio(self, tmp_path: Path, monkeypatch) -> None:
        engine = SherpaOnnxEngine(make_model_dir(tmp_path), lead_in_ms=600)
        seen: dict[str, np.ndarray] = {}
        engine._recognizer = _FakeRecognizer(seen, text="テストです")  # type: ignore[assignment]

        pcm = np.full(SAMPLE_RATE, 1000, dtype=np.int16)  # 1秒ぶんの非ゼロ
        engine.transcribe(pcm, SAMPLE_RATE)

        audio = seen["audio"]
        lead = SAMPLE_RATE * 600 // 1000
        assert audio.size == pcm.size + lead
        assert np.all(audio[:lead] == 0.0)  # 足されたのは無音
        assert np.all(audio[lead:] != 0.0)  # 元の音声は欠けていない

    def test_zero_lead_in_passes_the_audio_through(self, tmp_path: Path) -> None:
        engine = SherpaOnnxEngine(make_model_dir(tmp_path), lead_in_ms=0)
        seen: dict[str, np.ndarray] = {}
        engine._recognizer = _FakeRecognizer(seen, text="テストです")  # type: ignore[assignment]

        pcm = np.full(SAMPLE_RATE, 1000, dtype=np.int16)
        engine.transcribe(pcm, SAMPLE_RATE)
        assert seen["audio"].size == pcm.size

    def test_negative_lead_in_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            SherpaOnnxEngine(make_model_dir(tmp_path), lead_in_ms=-1)


class TestResult:
    def test_empty_text_reports_no_speech(self, tmp_path: Path) -> None:
        """transducer に no_speech_prob は無いので、空のときだけ 1.0 を立てる。

        これで幻覚フィルタ（E-04）の "empty" 判定に乗る。
        """
        engine = SherpaOnnxEngine(make_model_dir(tmp_path))
        engine._recognizer = _FakeRecognizer({}, text="   ")  # type: ignore[assignment]
        result = engine.transcribe(np.zeros(SAMPLE_RATE, dtype=np.int16), SAMPLE_RATE)
        assert result.text == ""
        assert result.no_speech_prob == 1.0

    def test_non_empty_text_passes_the_numeric_hallucination_checks(self, tmp_path: Path) -> None:
        """確信度の相当物が無いため、数値3項目は中立値で通す（判定は既知フレーズ辞書のみ）。"""
        from server.asr.hallucination import hallucination_reason

        engine = SherpaOnnxEngine(make_model_dir(tmp_path))
        engine._recognizer = _FakeRecognizer({}, text="光合成には日光が必要です")  # type: ignore[assignment]
        result = engine.transcribe(np.zeros(SAMPLE_RATE, dtype=np.int16), SAMPLE_RATE)
        assert hallucination_reason(result) is None

    def test_known_hallucination_phrase_is_still_caught(self, tmp_path: Path) -> None:
        from server.asr.hallucination import hallucination_reason

        engine = SherpaOnnxEngine(make_model_dir(tmp_path))
        engine._recognizer = _FakeRecognizer({}, text="ご視聴ありがとうございました")  # type: ignore[assignment]
        result = engine.transcribe(np.zeros(SAMPLE_RATE, dtype=np.int16), SAMPLE_RATE)
        assert hallucination_reason(result) == "known_phrase"

    def test_wrong_sample_rate_is_rejected(self, tmp_path: Path) -> None:
        engine = SherpaOnnxEngine(make_model_dir(tmp_path))
        engine._recognizer = _FakeRecognizer({}, text="テストです")  # type: ignore[assignment]
        with pytest.raises(ValueError):
            engine.transcribe(np.zeros(8000, dtype=np.int16), 8000)


class TestThreads:
    def test_zero_threads_folds_to_a_usable_default(self, tmp_path: Path) -> None:
        """`asr.cpu_threads: 0` は「ライブラリ既定」の規約。sherpa には 0 を渡せない。"""
        engine = SherpaOnnxEngine(make_model_dir(tmp_path), num_threads=0)
        assert engine._num_threads > 0


class TestConfig:
    def test_defaults_match_the_measured_winner(self) -> None:
        """既定値が #28 の実測結果からずれたら気付けるようにしておく。"""
        sherpa = AsrConfig().sherpa
        assert sherpa.model == "reazonspeech-k2-v2"
        assert sherpa.lead_in_ms == 600  # 0 だと CER が 19.70% に跳ねる
        assert sherpa.decoding_method == "modified_beam_search"

    def test_negative_lead_in_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            SherpaConfig(lead_in_ms=-1)

    def test_hotwords_file_resolves_against_the_repo_root(self) -> None:
        resolved = SherpaConfig(hotwords_file="tests/fixtures/ja_hotwords.txt").resolved_hotwords_file()
        assert resolved is not None and resolved.is_absolute()

    def test_no_hotwords_file_means_none(self) -> None:
        assert SherpaConfig().resolved_hotwords_file() is None


class _FakeRecognizer:
    """sherpa_onnx.OfflineRecognizer の最小スタブ（渡された音声を記録する）。"""

    def __init__(self, seen: dict, text: str) -> None:
        self._seen = seen
        self._text = text

    def create_stream(self) -> "_FakeStream":
        return _FakeStream(self._seen, self._text)

    def decode_stream(self, stream: "_FakeStream") -> None:
        stream.decoded = True


class _FakeStream:
    def __init__(self, seen: dict, text: str) -> None:
        self._seen = seen
        self.decoded = False
        self.result = type("R", (), {"text": text})()

    def accept_waveform(self, sample_rate: int, audio: np.ndarray) -> None:
        self._seen["sample_rate"] = sample_rate
        self._seen["audio"] = audio


class TestBlankPenalty:
    """授業動画の実測: 長い発話で文が丸ごと落ちる。blank_penalty が脱落を抑える。"""

    def test_default_matches_the_lesson_measurement(self) -> None:
        assert SherpaConfig().blank_penalty == 1.5

    def test_negative_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            SherpaConfig(blank_penalty=-0.1)
        with pytest.raises(ValueError):
            SherpaOnnxEngine(make_model_dir(tmp_path), blank_penalty=-0.1)

    def test_penalty_reaches_the_recognizer(self, tmp_path: Path, monkeypatch) -> None:
        import sys
        import types

        seen: dict = {}

        def fake_from_transducer(**kwargs):
            seen.update(kwargs)
            return _FakeRecognizer({}, text="")

        fake_module = types.ModuleType("sherpa_onnx")
        fake_module.OfflineRecognizer = types.SimpleNamespace(from_transducer=fake_from_transducer)  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "sherpa_onnx", fake_module)
        SherpaOnnxEngine(make_model_dir(tmp_path), blank_penalty=1.5).warmup()
        assert seen["blank_penalty"] == 1.5


class _TimedRecognizer:
    """長い入力では冒頭の文を落とし、短い入力なら出す ReazonSpeech の挙動を再現するスタブ。

    授業動画の実測: 冒頭4秒の文は単独なら認識されるが、後ろに発話が続いて
    入力が8秒を超えると出力されなくなる。
    """

    def __init__(self) -> None:
        self.decoded_seconds: list[float] = []

    def create_stream(self) -> "_TimedStream":
        return _TimedStream(self)

    def decode_stream(self, stream: "_TimedStream") -> None:
        seconds = stream.audio.size / SAMPLE_RATE
        self.decoded_seconds.append(seconds)
        if seconds > 8.0:  # 冒頭の文が消え、雑音の1文字と後半だけが残る
            stream.result = _timed_result(["イ", "続", "い", "て"], [0.0, 4.64, 4.76, 5.0])
        else:
            stream.result = _timed_result(["花", "粉", "症"], [0.9, 1.2, 1.5])


class _TimedStream:
    def __init__(self, recognizer: _TimedRecognizer) -> None:
        self.audio = np.zeros(0, dtype=np.float32)
        self.result = None

    def accept_waveform(self, sample_rate: int, audio: np.ndarray) -> None:
        self.audio = audio


def _timed_result(tokens: list[str], timestamps: list[float]):
    return type("R", (), {"text": "".join(tokens), "tokens": tokens, "timestamps": timestamps})()


class TestOpeningDropRefill:
    """長い発話で冒頭の文が丸ごと消える脱落（docs/bench/2026-10-25-lesson-asr.md）。

    トークンが出ない長い空白を検出し、その区間だけ再デコードして補う。
    """

    def test_dropped_opening_is_recovered(self, tmp_path: Path) -> None:
        engine = SherpaOnnxEngine(make_model_dir(tmp_path), lead_in_ms=600, refill_gap_s=1.5)
        engine._recognizer = _TimedRecognizer()  # type: ignore[assignment]
        result = engine.transcribe(np.full(SAMPLE_RATE * 20, 1000, dtype=np.int16), SAMPLE_RATE)
        assert result.text == "花粉症続いて"

    def test_refill_off_keeps_the_single_decode(self, tmp_path: Path) -> None:
        engine = SherpaOnnxEngine(make_model_dir(tmp_path), lead_in_ms=600, refill_gap_s=0.0)
        recognizer = _TimedRecognizer()
        engine._recognizer = recognizer  # type: ignore[assignment]
        result = engine.transcribe(np.full(SAMPLE_RATE * 20, 1000, dtype=np.int16), SAMPLE_RATE)
        assert result.text == "イ続いて"
        assert len(recognizer.decoded_seconds) == 1

    def test_no_gap_means_no_extra_decode(self, tmp_path: Path) -> None:
        engine = SherpaOnnxEngine(make_model_dir(tmp_path), lead_in_ms=600, refill_gap_s=1.5)
        recognizer = _TimedRecognizer()
        engine._recognizer = recognizer  # type: ignore[assignment]
        result = engine.transcribe(np.full(SAMPLE_RATE * 5, 1000, dtype=np.int16), SAMPLE_RATE)
        assert result.text == "花粉症"
        assert len(recognizer.decoded_seconds) == 1

    def test_noise_between_isolated_tokens_is_not_reread(self, tmp_path: Path) -> None:
        """雑音だけの20秒で両端に1文字ずつ出たとき、間の無音を丸ごと読み直さない。"""
        engine = SherpaOnnxEngine(make_model_dir(tmp_path), lead_in_ms=600, refill_gap_s=1.5)
        recognizer = _TimedRecognizer()
        recognizer.decode_stream = lambda stream: (  # type: ignore[method-assign]
            recognizer.decoded_seconds.append(stream.audio.size / SAMPLE_RATE),
            setattr(stream, "result", _timed_result(["う", "ん"], [0.0, 19.96])),
        )
        engine._recognizer = recognizer  # type: ignore[assignment]
        result = engine.transcribe(np.full(SAMPLE_RATE * 20, 10, dtype=np.int16), SAMPLE_RATE)
        assert result.text == "うん"
        assert len(recognizer.decoded_seconds) == 1

    def test_default_matches_the_lesson_measurement(self) -> None:
        assert SherpaConfig().refill_gap_s == 1.5
