"""発話セグメンテーション。

VoiceSegmenter はフレーム単位のVAD判定から発話セグメントを組み立てる状態機械:
無音 min_silence_ms 継続で発話確定、max_utterance_s で強制分割（plan.md E-03）。

#27 で2つ増えた（どちらも既定では無効 = 現行と同一の挙動）:
  - start_speech_ms: 発話開始に必要な連続音声時間。VAD の誤検知1フレームで
    発話が立ち上がるのを防ぐ（Parapper B-3）
  - force_silence_ms: この長さの無音に達したら TurnBoundary を発行する。
    後段の TurnAssembler が「文法が継続と言っても、ここは無条件で切る」印に使う。
    None なら1つも発行しない

#29 でさらに2つ増えた（どちらも既定では無効 = 現行と同一の挙動）:
  - interim_silence_ms: 発話の**途中**でこの長さの無音に達したら InterimSegment を発行する。
    発話は閉じない。partial 字幕のための「息継ぎ駆動」の引き金（Parapper）。
    None なら1つも発行しない
  - SpeechActivity: 発話開始または進行中の有声音を feed() ごとに最大1件返す。
    ASR キューへ入れず、発話インジケーターを即座に更新する。

フレーム判定器は差し替え可能: 本番は SileroVAD（ONNX, 32msフレーム）、
テスト・フォールバック用に EnergyVAD（RMS閾値, 100msフレーム）。
"""

from __future__ import annotations

import inspect
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import numpy as np

if TYPE_CHECKING:
    from server.config import VadConfig

# 強制分割で切る位置を探す範囲（上限の直前の秒数）。この中で一番静かなフレームで切る
FORCE_LOOKBACK_S = 2
_BUNDLED_SILERO_MODEL = Path(__file__).resolve().parent / "assets" / "silero_vad_v6.onnx"
_SILERO_SESSIONS: dict[Path, Any] = {}


def _load_silero_session(model_path: Path | None = None) -> Any:
    """同梱の Silero VAD ONNX モデルを onnxruntime で直接読み込む。"""
    resolved = (_BUNDLED_SILERO_MODEL if model_path is None else Path(model_path)).resolve()
    cached = _SILERO_SESSIONS.get(resolved)
    if cached is not None:
        return cached
    if not resolved.is_file():
        raise FileNotFoundError(f"Silero VAD ONNX モデルが見つかりません: {resolved}")
    import onnxruntime as ort  # type: ignore[import-untyped]

    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.log_severity_level = 3
    session = ort.InferenceSession(
        str(resolved),
        providers=["CPUExecutionProvider"],
        sess_options=options,
    )
    _SILERO_SESSIONS[resolved] = session
    return session


class FrameVAD(Protocol):
    frame_ms: int  # この実装が要求する判定フレーム長

    def is_speech(self, frame: np.ndarray) -> bool: ...

    def reset(self) -> None: ...


class EnergyVAD:
    """RMSエネルギーによるVAD（int16スケールの閾値）。テスト・フォールバック用。"""

    frame_ms = 100

    def __init__(
        self, threshold: float = 300.0, *, continue_threshold: float | None = None
    ) -> None:
        self.threshold = threshold
        self.continue_threshold = threshold if continue_threshold is None else continue_threshold

    def is_speech(self, frame: np.ndarray, *, continuing: bool = False) -> bool:
        if frame.size == 0:
            return False
        rms = float(np.sqrt(np.mean(np.square(frame.astype(np.float64)))))
        limit = self.continue_threshold if continuing else self.threshold
        return rms > limit

    def reset(self) -> None:
        pass


class SileroVAD:
    """Silero VAD（同梱 ONNX モデル）のストリーミング利用。

    512サンプル（32ms @16kHz）単位で音声確率を返す。ONNXセッションを直接呼び、
    h/c 状態と直前64サンプルの文脈を自前で保持する。
    """

    FRAME_SAMPLES = 512
    _CONTEXT_SAMPLES = 64
    frame_ms = 32  # 512サンプル @16kHz

    def __init__(
        self,
        threshold: float = 0.5,
        *,
        continue_threshold: float | None = None,
        model_path: Path | None = None,
        session: Any | None = None,
    ) -> None:
        self._session = session if session is not None else _load_silero_session(model_path)
        self.threshold = threshold
        self.continue_threshold = (
            min(threshold, 0.35) if continue_threshold is None else continue_threshold
        )
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._context = np.zeros(self._CONTEXT_SAMPLES, dtype=np.float32)

    def reset(self) -> None:
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._context = np.zeros(self._CONTEXT_SAMPLES, dtype=np.float32)

    def speech_probability(self, frame: np.ndarray) -> float:
        audio = frame.astype(np.float32) / 32768.0
        if audio.size != self.FRAME_SAMPLES:  # 防御。VoiceSegmenter は常に固定長を渡す
            padded = np.zeros(self.FRAME_SAMPLES, dtype=np.float32)
            padded[: min(audio.size, self.FRAME_SAMPLES)] = audio[: self.FRAME_SAMPLES]
            audio = padded
        model_input = np.concatenate([self._context, audio])[None, :]
        out, self._h, self._c = self._session.run(
            None, {"input": model_input, "h": self._h, "c": self._c}
        )
        self._context = audio[-self._CONTEXT_SAMPLES:]
        return float(np.asarray(out).reshape(-1)[0])

    def is_speech(self, frame: np.ndarray, *, continuing: bool = False) -> bool:
        limit = self.continue_threshold if continuing else self.threshold
        return self.speech_probability(frame) > limit


def build_frame_vad(vad_config: VadConfig) -> FrameVAD:
    """設定から FrameVAD 実装を作る。フレーム長は各実装の frame_ms 属性が持つ。"""
    if vad_config.engine == "silero":
        return SileroVAD(vad_config.threshold, continue_threshold=vad_config.continue_threshold)
    if vad_config.engine == "energy":
        if vad_config.threshold <= 1.0:
            # silero用の確率閾値のまま energy に切り替えると全フレームが音声判定になる
            raise ValueError(
                f"energy VAD の threshold は int16 RMS スケール（例: 300）。"
                f"現在値 {vad_config.threshold} は silero 用の確率閾値の可能性"
            )
        cont = (
            vad_config.continue_threshold
            if vad_config.continue_threshold is not None and vad_config.continue_threshold > 1.0
            else None
        )
        return EnergyVAD(vad_config.threshold, continue_threshold=cont)
    raise ValueError(f"未知のVADエンジン: {vad_config.engine}")


def _make_speech_detector(vad: FrameVAD) -> Callable[[np.ndarray, bool], bool]:
    if "continuing" in inspect.signature(vad.is_speech).parameters:
        fn: Callable[..., bool] = vad.is_speech
        return lambda frame, continuing: fn(frame, continuing=continuing)
    return lambda frame, _continuing: vad.is_speech(frame)


@dataclass
class Segment:
    pcm: np.ndarray  # int16 mono
    t_start: float  # 音声先頭からの秒
    t_end: float  # 最後に音声を検出したフレームの末尾（秒）
    closed_at: float  # time.monotonic()。delay_ms 計測の起点
    forced: bool = False  # max_utterance_s による強制分割か
    vad_wait_ms: int = 0  # 最終有声フレームから Segment 確定までの無音待ち（ms）


@dataclass
class InterimSegment:
    """発話の**途中**の音声（#29）。`Segment` と違い、この時点で発話は閉じていない。

    `interim_silence_ms` の短い無音（息継ぎ）を引き金に、そこまでの音声のコピーを持って
    発行される。後段は partial 字幕のために ASR を走らせるが、**確定字幕の経路には
    一切関与しない**（履歴・記録・翻訳のいずれにも載らない）。

    `pcm` は `Segment` と重複する音声である。同じ音声を2回 ASR に通すのが partial の
    コストそのもので、#28 で固定費が 1.088s → 0.027s になったから成立している。
    """

    pcm: np.ndarray  # int16 mono。発話開始からこのフレームまでのコピー
    t_start: float  # 音声先頭からの秒
    t_end: float  # 最後に音声を検出したフレームの末尾（秒）
    at: float  # time.monotonic()。first partial latency の起点


@dataclass
class TurnBoundary:
    """force_silence_ms 以上の無音を観測した印（#27）。音声は持たない。

    Segment とは別に、同じ順序で流す。Segment を min_silence_ms（morph では 320ms）で
    即座に出して ASR を始めつつ、「その後も無音が続いたか」を後追いで伝えるための印。
    force_silence_ms の到達を待ってから Segment を出すと、短くした意味が消える。
    """

    at: float  # 音声先頭からの秒（無音がしきい値に達した時刻）
    closed_at: float  # time.monotonic()


@dataclass(frozen=True)
class SpeechActivity:
    """この feed バッチで発話開始または継続音声を検出した。"""


SegmenterEvent = Segment | TurnBoundary | InterimSegment | SpeechActivity


class VoiceSegmenter:
    def __init__(
        self,
        vad: FrameVAD,
        *,
        sample_rate: int = 16000,
        min_silence_ms: int = 500,
        max_utterance_s: int = 30,
        frame_ms: int = 100,
        pre_roll_ms: int = 240,
        start_speech_ms: int = 0,
        force_silence_ms: int | None = None,
        interim_silence_ms: int | None = None,
    ) -> None:
        if force_silence_ms is not None and force_silence_ms < min_silence_ms:
            raise ValueError(
                f"force_silence_ms({force_silence_ms}) は min_silence_ms({min_silence_ms}) "
                "以上にすること（Segment より先に Turn が確定してしまう）"
            )
        self._vad = vad
        self._detect_speech = _make_speech_detector(vad)
        self._sample_rate = sample_rate
        self._frame_len = sample_rate * frame_ms // 1000
        # 切り上げ: フレーム長で割り切れない場合も「min_silence_ms 以上の無音」を保証する
        self._silence_frames_to_close = max(1, -(-min_silence_ms // frame_ms))
        # 発話開始に必要な連続音声フレーム数（0/未満は1フレーム = 現行の挙動）
        self._speech_frames_to_open = max(1, -(-start_speech_ms // frame_ms))
        self._force_silence_frames = (
            None if force_silence_ms is None else max(1, -(-force_silence_ms // frame_ms))
        )
        # 発話の途中で InterimSegment を出す無音フレーム数（#29）。None で1つも出さない。
        # 切り上げなので「interim_silence_ms 以上の無音」を保証する
        self._interim_silence_frames = (
            None if interim_silence_ms is None else max(1, -(-interim_silence_ms // frame_ms))
        )
        # フレーム粒度で比較する。ms では違っても、切り上げで同じフレーム数に潰れることがある
        # （frame_ms=100 なら 96ms も 100ms も 1フレーム）。潰れた状態で有効にすると、
        # 同じフレームで interim と Segment 確定が同時に起き、interim が無意味になる
        if (
            self._interim_silence_frames is not None
            and self._interim_silence_frames >= self._silence_frames_to_close
        ):
            raise ValueError(
                f"interim_silence_ms({interim_silence_ms}) は min_silence_ms({min_silence_ms}) "
                f"より**フレーム単位で**短くすること（frame_ms={frame_ms} では "
                f"{self._interim_silence_frames} / {self._silence_frames_to_close} フレームで"
                "同じか長くなっており、Segment が先に閉じるので interim を出す意味がない）"
            )
        self._max_samples = max_utterance_s * sample_rate
        self._pending = np.zeros(0, dtype=np.int16)  # フレーム長未満の端数
        self._offset = 0  # 音声先頭からの処理済みサンプル数
        self.last_speech_at: float | None = None  # 最後に音声を検出した時刻（無音警告 E-01 用）
        self._frames: list[np.ndarray] = []
        self._utt_start_sample = 0
        self._last_speech_end_sample = 0
        self._silence_run = 0  # 短い物音を挟んでも累積する確定待ちの無音
        self._trailing_silence = self._silence_frames_to_close  # 連続無音が確定待ち未満なら継続閾値を使う
        self._speech_run = 0  # 発話の開始・再開を判定する連続音声フレーム数
        self._speech_before_dip = 0  # 無声区間の直前にあった、未確定の短い音声
        self._dip_frames = 0
        # 発話終了後、TurnBoundary をまだ出していない間だけ数える無音フレーム
        self._post_silence_run: int | None = None
        # プリロール: 発話開始判定の直前の音声を発話に含める（語頭の欠けを防ぐ。
        # VAD判定はフレーム粒度なので、開始フレームだけだと立ち上がりの子音が削れる）。
        # start_speech_ms ぶんのフレームも「開始と判定される前」なのでここに溜まる。
        # その数を足しておかないと、開始待ちのぶんだけプリロールが食われて語頭が削れる
        self._pre_roll_frames = max(0, pre_roll_ms // frame_ms)
        # 強制分割の直後は、確定前の短音節と次の音節の間の無声分も保持する。
        self._opening_frames = self._pre_roll_frames + self._speech_frames_to_open
        self._pre_roll: deque[np.ndarray] = deque(
            maxlen=self._opening_frames + self._silence_frames_to_close - 1
        )

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def is_open(self) -> bool:
        """発話が進行中か（#29）。生徒の「発話中」インジケーターの再評価に使う。"""
        return bool(self._frames)

    def feed(self, pcm: np.ndarray) -> list[SegmenterEvent]:
        """音声を処理し、SegmenterEvent を発生順に返す。

        force_silence_ms が None のときは TurnBoundary を1つも返さない。
        SpeechActivity は1バッチにつき最大1件返す。
        """
        events: list[SegmenterEvent] = []
        activity_emitted = False
        buf = np.concatenate([self._pending, pcm]) if self._pending.size else pcm
        n_frames = buf.size // self._frame_len
        for i in range(n_frames):
            frame = buf[i * self._frame_len : (i + 1) * self._frame_len]
            for event in self._process_frame(frame):
                if isinstance(event, SpeechActivity):
                    if activity_emitted:
                        continue
                    activity_emitted = True
                events.append(event)
        self._pending = np.array(buf[n_frames * self._frame_len :], dtype=np.int16)
        return events

    def flush(self) -> Segment | None:
        """進行中の発話を確定し、時刻を保って音声状態を破棄する（一時停止・終了時）。"""
        segment = self._current_segment(forced=False) if self._frames else None
        self._clear_audio_state()
        return segment

    def reset(self) -> None:
        """構築直後の状態へ戻す（新しい音声ストリームを流し始めるとき）。

        t_start/t_end は「音声先頭からの秒」なので、ストリームの先頭が変わる以上
        _offset も 0 に戻す。戻し忘れると次のストリームの時刻が前のぶんだけずれる。
        """
        self._clear_audio_state()
        self._offset = 0
        self.last_speech_at = None

    def _clear_audio_state(self) -> None:
        self._pending = np.zeros(0, dtype=np.int16)
        self._pre_roll.clear()
        self._vad.reset()
        self._post_silence_run = None
        self._reset_utterance()

    def _reset_utterance(self, *, keep_continuation: bool = False) -> None:
        self._frames = []
        self._utt_start_sample = 0
        self._last_speech_end_sample = 0
        self._silence_run = 0
        if not keep_continuation:
            self._trailing_silence = self._silence_frames_to_close
        self._speech_run = 0
        self._speech_before_dip = 0
        self._dip_frames = 0

    def _process_frame(self, frame: np.ndarray) -> list[SegmenterEvent]:
        self._offset += frame.size
        continuing = self._trailing_silence < self._silence_frames_to_close
        speech = self._detect_speech(frame, continuing)
        if speech:
            self._speech_run += 1
            self.last_speech_at = time.monotonic()
        else:
            if self._speech_run:
                self._speech_before_dip = (
                    self._speech_run if continuing and self._speech_run < self._speech_frames_to_open else 0
                )
                self._speech_run = 0
                self._dip_frames = 0
                if continuing:
                    # 分割後の語頭が未確定でも、直前の音声で連続無音は途切れる。
                    self._trailing_silence = 0
            if continuing:
                self._trailing_silence += 1
                if self._trailing_silence >= self._silence_frames_to_close:
                    self._speech_before_dip = 0
                elif self._speech_before_dip:
                    self._dip_frames += 1

        # 無声化の前後を合わせるときも、単発音2つだけでは再開しない。
        confirmed = self._speech_run >= self._speech_frames_to_open or (
            self._speech_before_dip > 0
            and self._speech_run + self._speech_before_dip >= max(3, self._speech_frames_to_open)
        )
        if not self._frames:
            self._pre_roll.append(frame)
            if not speech:
                return self._silence_boundary(additional_frames=1)
            if self._trailing_silence and not confirmed:
                return []
            return self._open()

        events: list[SegmenterEvent] = []
        self._frames.append(frame)
        if speech:
            self._trailing_silence = 0
            # 短音では確定待ちをやり直さない。短い無声化を挟んだ語尾の時刻は残す。
            if confirmed:
                self._silence_run = 0
            if self._silence_run < self._speech_frames_to_open:
                self._last_speech_end_sample = self._offset
                events.append(SpeechActivity())
        else:
            self._silence_run += 1
            if self._silence_run >= self._silence_frames_to_close:
                closed_segment = self._close(forced=False)
                # _close が今回の無音まで引き継ぐ。両方の期限が同じ枠に来る場合もある。
                return [closed_segment, *self._silence_boundary(additional_frames=0)]
            interim = self._maybe_interim()
            if interim is not None:
                events.append(interim)
        segment = self._maybe_force_close()
        if segment is not None:
            events.append(segment)
        return events

    def _open(self) -> list[SegmenterEvent]:
        self._post_silence_run = None
        opening = list(self._pre_roll)
        keep = self._opening_frames + (self._dip_frames if self._speech_before_dip else 0)
        if len(opening) > keep:
            del opening[:-keep]
        self._pre_roll.clear()
        self._utt_start_sample = self._offset - sum(f.size for f in opening)
        self._frames = opening
        self._last_speech_end_sample = self._offset
        self._silence_run = 0
        self._trailing_silence = 0
        segment = self._maybe_force_close()
        return [SpeechActivity()] if segment is None else [SpeechActivity(), segment]

    def _silence_boundary(self, *, additional_frames: int) -> list[SegmenterEvent]:
        """発話終了後に続く無音を数え、force_silence_ms に達したら1回だけ印を出す。"""
        if self._force_silence_frames is None or self._post_silence_run is None:
            return []
        self._post_silence_run += additional_frames
        if self._post_silence_run < self._force_silence_frames:
            return []
        self._post_silence_run = None  # 1つの無音区間につき1回だけ
        return [TurnBoundary(at=self._offset / self._sample_rate, closed_at=time.monotonic())]

    def _maybe_interim(self) -> InterimSegment | None:
        """発話の途中の無音が interim_silence_ms に達した最初のフレームで1回だけ出す（#29）。

        **`==` で見るのが要点**。`>=` にすると息継ぎが長引くあいだ毎フレーム発行され、
        「partial の回数が発話のリズムに比例する」という Parapper 方式の前提が崩れる
        （タイマー駆動と変わらなくなり CPU 予算が読めなくなる）。
        """
        if self._silence_run != self._interim_silence_frames:
            return None
        return InterimSegment(
            pcm=np.concatenate(self._frames),
            t_start=self._utt_start_sample / self._sample_rate,
            t_end=self._last_speech_end_sample / self._sample_rate,
            at=time.monotonic(),
        )

    def _maybe_force_close(self) -> Segment | None:
        """上限に達したら、直前 FORCE_LOOKBACK_S の中で一番静かなフレームで切る。

        上限ちょうどで切ると語の途中が割れ、次の Segment の文頭の語が別の語に化ける
        （授業動画の実測。docs/bench/2026-10-25-lesson-asr.md）。切った後ろに音声が
        あれば次の発話へ持ち越し、無声だけなら今の発話に含めて閉じる。
        """
        if self._offset - self._utt_start_sample < self._max_samples:
            return None
        lookback = min(len(self._frames) // 2, -(-FORCE_LOOKBACK_S * self._sample_rate // self._frame_len))
        tail = self._frames[len(self._frames) - lookback :]
        quietest = int(np.argmin([np.abs(f.astype(np.int32)).mean() for f in tail])) if tail else 0
        keep = len(self._frames) - lookback + quietest + 1
        carried = self._frames[keep:]
        if len(carried) <= self._trailing_silence:
            return self._close(forced=True)
        kept = self._frames[:keep]
        cut_sample = self._utt_start_sample + sum(f.size for f in kept)
        speech_end = min(self._last_speech_end_sample, cut_sample)
        segment = Segment(
            pcm=np.concatenate(kept),
            t_start=self._utt_start_sample / self._sample_rate,
            t_end=speech_end / self._sample_rate,
            closed_at=time.monotonic(),
            forced=True,
            vad_wait_ms=max(0, int(round((self._offset - speech_end) / self._sample_rate * 1000))),
        )
        self._frames = carried
        self._utt_start_sample = cut_sample
        self._last_speech_end_sample = max(self._last_speech_end_sample, cut_sample)
        self._post_silence_run = None  # 発話は続いているので無音待ちではない
        return segment

    def _current_segment(self, forced: bool) -> Segment:
        return Segment(
            pcm=np.concatenate(self._frames),
            t_start=self._utt_start_sample / self._sample_rate,
            t_end=self._last_speech_end_sample / self._sample_rate,
            closed_at=time.monotonic(),
            forced=forced,
            vad_wait_ms=max(
                0,
                int(round((self._offset - self._last_speech_end_sample) / self._sample_rate * 1000)),
            ),
        )

    def _close(self, forced: bool) -> Segment:
        handoff_frames: list[np.ndarray] = []
        if not forced and len(self._frames) > self._trailing_silence:
            handoff = min(self._trailing_silence // 2, self._pre_roll_frames)
            if handoff > 0:
                handoff_frames = self._frames[-handoff:]
                self._frames = self._frames[:-handoff]
        segment = self._current_segment(forced)
        # 直前まで数えていた無音を引き継ぐ（無音で閉じた場合は
        # すでに _silence_frames_to_close ぶん経っている）
        self._post_silence_run = self._silence_run
        # 分割位置が強制上限や短い語頭直後の無声化に重なれば、継続閾値を引き継ぐ。
        self._reset_utterance(keep_continuation=forced or self._speech_before_dip > 0)
        if handoff_frames:
            self._pre_roll.extend(handoff_frames)
        return segment
