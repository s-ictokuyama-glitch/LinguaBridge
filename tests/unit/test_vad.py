"""VoiceSegmenter の発話セグメンテーション（無音500ms終了・30s強制分割）のユニットテスト。"""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from server.asr.fake_engine import FakeASREngine
from server.audio.vad import (
    EnergyVAD,
    Segment,
    SileroVAD,
    SpeechActivity,
    TurnBoundary,
    VoiceSegmenter,
    build_frame_vad,
)
from server.config import AppConfig, VadConfig, load_config
from server.mt.fake_engine import FakeTranslationEngine
from server.pipeline import Pipeline
from server.roster import Roster
from tests.helpers import SAMPLE_RATE, chunks, silence_pcm, speech_pcm


def make_segmenter(min_silence_ms: int = 500, max_utterance_s: int = 30) -> VoiceSegmenter:
    return VoiceSegmenter(
        EnergyVAD(threshold=300),
        sample_rate=SAMPLE_RATE,
        min_silence_ms=min_silence_ms,
        max_utterance_s=max_utterance_s,
    )


def feed_all(seg: VoiceSegmenter, pcm: np.ndarray) -> list:
    out = []
    for chunk in chunks(pcm):
        out.extend(
            event
            for event in seg.feed(np.frombuffer(chunk, dtype=np.int16))
            if not isinstance(event, SpeechActivity)
        )
    return out


def test_speech_followed_by_silence_yields_one_segment():
    seg = make_segmenter()
    pcm = np.concatenate([speech_pcm(2000, 1.0), silence_pcm(0.8)])
    segments = feed_all(seg, pcm)
    assert len(segments) == 1
    s = segments[0]
    assert s.t_start == pytest.approx(0.0, abs=0.15)
    assert s.t_end == pytest.approx(1.0, abs=0.15)
    # FakeASR の規約が成立するよう、先頭の非ゼロサンプルはパターン値
    nonzero = s.pcm[s.pcm != 0]
    assert nonzero.size > 0 and int(nonzero[0]) == 2000
    assert not s.forced


def test_silence_only_yields_nothing():
    seg = make_segmenter()
    assert feed_all(seg, silence_pcm(3.0)) == []
    assert seg.flush() is None


def test_short_pause_does_not_split():
    seg = make_segmenter(min_silence_ms=500)
    pcm = np.concatenate(
        [speech_pcm(1000, 0.5), silence_pcm(0.3), speech_pcm(1000, 0.5), silence_pcm(0.8)]
    )
    segments = feed_all(seg, pcm)
    assert len(segments) == 1


def test_two_utterances_split_by_long_silence():
    seg = make_segmenter()
    pcm = np.concatenate(
        [speech_pcm(1000, 0.5), silence_pcm(0.8), speech_pcm(2000, 0.5), silence_pcm(0.8)]
    )
    segments = feed_all(seg, pcm)
    assert len(segments) == 2
    assert int(segments[0].pcm[segments[0].pcm != 0][0]) == 1000
    assert int(segments[1].pcm[segments[1].pcm != 0][0]) == 2000
    # 2発話目の開始は1発話目の終了より後
    assert segments[1].t_start > segments[0].t_end


def test_forced_split_at_max_utterance():
    seg = make_segmenter(max_utterance_s=2)
    segments = feed_all(seg, speech_pcm(1000, 5.0))
    # 2秒で強制分割が起き、話し続けている間に少なくとも2回発火する
    assert len(segments) >= 2
    assert all(s.forced for s in segments)
    assert segments[0].pcm.size <= 2 * SAMPLE_RATE + SAMPLE_RATE // 10


def test_flush_returns_open_utterance():
    seg = make_segmenter()
    assert feed_all(seg, speech_pcm(3000, 1.0)) == []  # 無音が来ていないので未確定
    flushed = seg.flush()
    assert flushed is not None
    assert int(flushed.pcm[flushed.pcm != 0][0]) == 3000
    assert seg.flush() is None  # 二重フラッシュは空


@pytest.mark.parametrize("old_value,old_frames", [(0, 2), (1000, 1), (1000, 2), (1000, 3)])
def test_flush_discards_old_audio_and_requires_a_fresh_onset(old_value: int, old_frames: int):
    seg = VoiceSegmenter(EnergyVAD(300), frame_ms=32, start_speech_ms=96)
    old_pcm = np.full(old_frames * 512, old_value, dtype=np.int16)
    seg.feed(np.concatenate([old_pcm, np.full(17, 1500, dtype=np.int16)]))

    last_speech_at = seg.last_speech_at
    previous = seg.flush()
    assert seg.last_speech_at == last_speech_at
    if old_value and old_frames == 3:
        assert previous is not None
        np.testing.assert_array_equal(previous.pcm, old_pcm)
        assert previous.t_start == 0.0
        assert previous.t_end == pytest.approx(old_frames * 0.032)
    else:
        assert previous is None
    assert seg.flush() is None

    new_frame = np.full(512, 2000, dtype=np.int16)
    assert seg.feed(new_frame) == []
    assert seg.feed(new_frame) == []
    assert [type(event) for event in seg.feed(new_frame)] == [SpeechActivity]
    resumed = seg.flush()
    assert resumed is not None
    np.testing.assert_array_equal(resumed.pcm, np.full(1536, 2000, dtype=np.int16))
    assert resumed.t_start == pytest.approx(old_frames * 0.032)
    assert resumed.t_end == pytest.approx((old_frames + 3) * 0.032)
    assert seg.flush() is None


def test_flush_cancels_boundary_pending_after_a_natural_close():
    seg = VoiceSegmenter(
        EnergyVAD(300), frame_ms=32, start_speech_ms=96,
        min_silence_ms=500, force_silence_ms=1000,
    )
    seg.feed(np.full(1536, 1000, dtype=np.int16))
    assert [type(event) for event in seg.feed(np.zeros(16 * 512, dtype=np.int16))] == [Segment]
    assert seg.flush() is None
    assert seg.feed(np.zeros(32 * 512, dtype=np.int16)) == []


@pytest.mark.parametrize("old_frames", [2, 3])
def test_flush_clears_detector_memory_before_resuming(old_frames: int):
    class StickyVAD(EnergyVAD):
        def __init__(self):
            super().__init__(300)
            self.speech = False

        def is_speech(self, frame):
            self.speech = self.speech or super().is_speech(frame)
            return self.speech

        def reset(self):
            self.speech = False

    seg = VoiceSegmenter(StickyVAD(), frame_ms=32, start_speech_ms=96)
    seg.feed(np.full(old_frames * 512, 1000, dtype=np.int16))
    seg.flush()
    assert seg.feed(np.zeros(1536, dtype=np.int16)) == []
    assert seg.flush() is None
    assert [type(event) for event in seg.feed(np.full(1536, 2000, dtype=np.int16))] == [SpeechActivity]
    assert seg.flush() is not None


def test_pre_roll_included_before_speech_onset():
    # 発話開始判定より前の音声（プリロール）がセグメント先頭に含まれる（語頭の欠け防止）
    seg = VoiceSegmenter(
        EnergyVAD(threshold=300),
        sample_rate=SAMPLE_RATE,
        min_silence_ms=500,
        max_utterance_s=30,
        pre_roll_ms=200,
    )
    pcm = np.concatenate([silence_pcm(1.0), speech_pcm(2000, 1.0), silence_pcm(0.8)])
    segments = feed_all(seg, pcm)
    assert len(segments) == 1
    s = segments[0]
    # 発話開始 t=1.0 の 200ms 前から始まる
    assert s.t_start == pytest.approx(0.8, abs=0.11)
    # プリロール分の無音が先頭に付き、FakeASR の先頭非ゼロ規約は保たれる
    assert s.pcm[0] == 0
    assert int(s.pcm[s.pcm != 0][0]) == 2000


def test_arbitrary_chunk_sizes_equivalent():
    pcm = np.concatenate([speech_pcm(2000, 1.0), silence_pcm(0.8)])
    seg = make_segmenter()
    segments = []
    data = pcm.tobytes()
    # 100msの倍数でない不揃いなチャンクで送る
    for i in range(0, len(data), 1234 * 2):
        segments.extend(
            event
            for event in seg.feed(np.frombuffer(data[i : i + 1234 * 2], dtype=np.int16))
            if isinstance(event, Segment)
        )
    segments.extend(
        event for event in seg.feed(np.zeros(0, dtype=np.int16)) if isinstance(event, Segment)
    )
    flushed = seg.flush()
    total = segments + ([flushed] if flushed else [])
    assert len(total) == 1


def test_reset_restarts_timeline_at_zero():
    """reset() 後の t_start/t_end は新しいストリームの先頭を 0 とする。

    複数の音源を1つの segmenter で続けて流すとき（ベンチの区切り計測 #24）に、
    前の音源のぶんだけ時刻がずれないこと。
    """
    seg = make_segmenter()
    feed_all(seg, np.concatenate([speech_pcm(2000, 1.0), silence_pcm(0.8)]))
    assert seg.last_speech_at is not None
    seg.reset()
    assert seg.last_speech_at is None
    segments = feed_all(seg, np.concatenate([speech_pcm(2000, 1.0), silence_pcm(0.8)]))
    assert len(segments) == 1
    assert segments[0].t_start == pytest.approx(0.0, abs=0.15)
    assert segments[0].t_end == pytest.approx(1.0, abs=0.15)


# ---- #27: start_speech_ms / TurnBoundary ----


def make_morph_segmenter(
    check_silence_ms: int = 320,
    start_speech_ms: int = 96,
    force_silence_ms: int = 640,
) -> VoiceSegmenter:
    """morph 戦略の分割パラメータ（Parapper 実測既定）。"""
    return VoiceSegmenter(
        EnergyVAD(threshold=300),
        sample_rate=SAMPLE_RATE,
        min_silence_ms=check_silence_ms,
        max_utterance_s=30,
        start_speech_ms=start_speech_ms,
        force_silence_ms=force_silence_ms,
    )


def test_simple_params_never_emit_turn_boundary():
    """既定（force_silence_ms=None）では #27 以前と同じく Segment だけが流れる。"""
    seg = make_segmenter()
    events = feed_all(seg, np.concatenate([speech_pcm(2000, 1.0), silence_pcm(3.0)]))
    assert [type(e).__name__ for e in events] == ["Segment"]


def test_boundary_fires_once_after_force_silence():
    seg = make_morph_segmenter()
    events = feed_all(seg, np.concatenate([speech_pcm(2000, 1.0), silence_pcm(3.0)]))
    kinds = [type(e).__name__ for e in events]
    assert kinds == ["Segment", "TurnBoundary"]  # 長い無音でも印は1つだけ
    boundary = events[1]
    # 発話終了(1.0s) から force_silence_ms 後。フレーム粒度(100ms)ぶんの誤差を許容
    assert boundary.at == pytest.approx(1.64, abs=0.11)


@pytest.mark.parametrize("check_ms,force_ms", [(96, 96), (80, 95), (64, 96)])
def test_boundary_arrives_on_the_first_frame_at_its_deadline(check_ms, force_ms):
    segmenter = VoiceSegmenter(
        EnergyVAD(300), frame_ms=32, min_silence_ms=check_ms, force_silence_ms=force_ms,
    )
    voiced = np.full(512, 2000, dtype=np.int16)
    quiet = np.zeros(512, dtype=np.int16)
    segmenter.feed(voiced)
    events = segmenter.feed(np.tile(quiet, 2))
    assert all(not isinstance(event, TurnBoundary) for event in events)
    events.extend(segmenter.feed(quiet))
    assert [type(event) for event in events] == [Segment, TurnBoundary]
    assert events[-1].at == pytest.approx(4 * 0.032)
    assert segmenter.feed(quiet) == []


@pytest.mark.parametrize("burst_frames", [1, 2])
def test_short_sound_does_not_reset_pending_boundary_deadline(burst_frames: int):
    seg = VoiceSegmenter(
        EnergyVAD(300), frame_ms=32, start_speech_ms=96,
        min_silence_ms=500, force_silence_ms=1000,
    )
    assert [type(e) for e in seg.feed(np.full(3 * 512, 1000, dtype=np.int16))] == [SpeechActivity]
    assert [type(e) for e in seg.feed(np.zeros(16 * 512, dtype=np.int16))] == [Segment]

    burst = np.full(burst_frames * 512, 2000, dtype=np.int16)
    assert seg.feed(burst) == []
    # 16フレームの無音にさらに15フレーム足しても31フレーム（期限未満）
    assert seg.feed(np.zeros(15 * 512, dtype=np.int16)) == []
    # 16フレーム目（通算32フレーム）で TurnBoundary が発火する（単発ノイズでリセットされない）
    events = seg.feed(np.zeros(512, dtype=np.int16))
    assert [type(e) for e in events] == [TurnBoundary]
    assert events[0].at == pytest.approx((3 + 16 + burst_frames + 16) * 0.032)

    assert seg.feed(np.zeros(32 * 512, dtype=np.int16)) == []
    assert seg.feed(burst) == []
    assert seg.feed(np.zeros(32 * 512, dtype=np.int16)) == []


def test_intermittent_single_frame_noise_does_not_starve_turn_boundary():
    """start_speech_ms 未満の単発ノイズが断続的に入っても TurnBoundary が飢餓しない。"""
    seg = VoiceSegmenter(
        EnergyVAD(300), frame_ms=32, start_speech_ms=96,
        min_silence_ms=500, force_silence_ms=1000,
    )
    seg.feed(np.full(3 * 512, 1000, dtype=np.int16))
    assert [type(e) for e in seg.feed(np.zeros(16 * 512, dtype=np.int16))] == [Segment]

    noise = np.full(512, 2000, dtype=np.int16)
    quiet = np.zeros(2 * 512, dtype=np.int16)
    boundaries: list[TurnBoundary] = []
    for _ in range(10):
        boundaries.extend(e for e in seg.feed(noise) if isinstance(e, TurnBoundary))
        boundaries.extend(e for e in seg.feed(quiet) if isinstance(e, TurnBoundary))
    assert len(boundaries) == 1


def test_real_speech_at_deadline_eve_does_not_emit_premature_boundary():
    """期限直前（31フレーム無音後）に本物の発話（3フレーム）が始まっても誤って切らない。"""
    seg = VoiceSegmenter(
        EnergyVAD(300), frame_ms=32, start_speech_ms=96,
        min_silence_ms=500, force_silence_ms=1000,
    )
    seg.feed(np.full(3 * 512, 1000, dtype=np.int16))
    assert [type(e) for e in seg.feed(np.zeros(31 * 512, dtype=np.int16))] == [Segment]
    events = seg.feed(np.full(3 * 512, 2000, dtype=np.int16))
    assert not any(isinstance(e, TurnBoundary) for e in events)
    assert any(isinstance(e, SpeechActivity) for e in events)
    assert seg.is_open


def test_short_gap_closes_segment_without_boundary():
    """320ms 以上 640ms 未満の間: Segment は割れるが Turn は割らない（印が出ない）。"""
    seg = make_morph_segmenter()
    pcm = np.concatenate(
        [speech_pcm(1000, 0.6), silence_pcm(0.4), speech_pcm(2000, 0.6), silence_pcm(0.4)]
    )
    events = feed_all(seg, pcm)
    assert [type(e).__name__ for e in events] == ["Segment", "Segment"]


def test_long_gap_closes_segment_and_marks_the_turn():
    seg = make_morph_segmenter()
    pcm = np.concatenate(
        [speech_pcm(1000, 0.6), silence_pcm(0.9), speech_pcm(2000, 0.6), silence_pcm(0.9)]
    )
    kinds = [type(e).__name__ for e in feed_all(seg, pcm)]
    assert kinds == ["Segment", "TurnBoundary", "Segment", "TurnBoundary"]


def test_start_speech_ms_ignores_a_single_false_positive_frame():
    """VAD の誤検知1フレームで発話が立ち上がらない（Parapper B-3）。"""
    seg = make_morph_segmenter(start_speech_ms=300)  # 100msフレーム × 3枚が必要
    pcm = np.concatenate([silence_pcm(0.5), speech_pcm(2000, 0.1), silence_pcm(1.5)])
    assert feed_all(seg, pcm) == []
    assert seg.flush() is None


def test_start_speech_ms_still_keeps_the_onset_audio():
    """開始判定に使ったフレームは発話に含める（語頭を切り落とさない）。"""
    seg = make_morph_segmenter(start_speech_ms=300)
    pcm = np.concatenate([silence_pcm(0.5), speech_pcm(2000, 1.0), silence_pcm(0.5)])
    segments = [e for e in feed_all(seg, pcm) if isinstance(e, Segment)]
    assert len(segments) == 1
    assert segments[0].t_start == pytest.approx(0.26, abs=0.11)  # プリロール240ms前から
    assert int(segments[0].pcm[segments[0].pcm != 0][0]) == 2000


def test_flush_does_not_emit_a_boundary():
    """flush は無音待ちではないので TurnBoundary を出さない（pipeline 側が打ち切る）。"""
    seg = make_morph_segmenter()
    feed_all(seg, np.concatenate([speech_pcm(2000, 1.0), silence_pcm(0.1)]))
    assert isinstance(seg.flush(), Segment)
    assert feed_all(seg, silence_pcm(3.0)) == []


def test_force_silence_shorter_than_check_silence_is_rejected():
    with pytest.raises(ValueError, match="force_silence_ms"):
        VoiceSegmenter(
            EnergyVAD(threshold=300),
            sample_rate=SAMPLE_RATE,
            min_silence_ms=320,
            force_silence_ms=200,
        )


# ---- interim（partial 字幕の引き金）と発話開始カウンタ（#29） ----


def make_interim_segmenter(interim_silence_ms: int = 96) -> VoiceSegmenter:
    """partial 有効時の分割パラメータ（既定 morph の 500ms + interim 96ms）。"""
    return VoiceSegmenter(
        EnergyVAD(threshold=300),
        sample_rate=SAMPLE_RATE,
        min_silence_ms=500,
        max_utterance_s=30,
        start_speech_ms=96,
        force_silence_ms=1000,
        interim_silence_ms=interim_silence_ms,
    )


def test_interim_disabled_by_default():
    """partial 無効（interim_silence_ms=None）では #29 以前と同じ列が流れる。"""
    seg = make_morph_segmenter()
    pcm = np.concatenate(
        [speech_pcm(1000, 0.6), silence_pcm(0.2), speech_pcm(2000, 0.6), silence_pcm(1.5)]
    )
    kinds = [type(e).__name__ for e in feed_all(seg, pcm)]
    assert "InterimSegment" not in kinds


def test_interim_fires_at_a_mid_utterance_pause_without_splitting():
    """文中の短い間（96ms以上・500ms未満）で interim が1つ出るが、Segment は割れない。

    partial の価値が出るのはこの区間だけ。500ms に達する間はどのみち Segment が閉じるので、
    その interim は「確定の少し前に同じ文を出した」だけになる。
    """
    seg = make_interim_segmenter()
    pcm = np.concatenate(
        [speech_pcm(2000, 0.8), silence_pcm(0.3), speech_pcm(2000, 0.8), silence_pcm(1.5)]
    )
    kinds = [type(e).__name__ for e in feed_all(seg, pcm)]
    # 文中の間で interim → 発話末で interim → Segment 確定 → TurnBoundary
    assert kinds == ["InterimSegment", "InterimSegment", "Segment", "TurnBoundary"]


def test_interim_fires_once_per_silence_gap():
    """1つの無音区間につき1回だけ。長引く間で毎フレーム出すと息継ぎ駆動でなくなる。"""
    seg = make_interim_segmenter()
    events = feed_all(seg, np.concatenate([speech_pcm(2000, 1.0), silence_pcm(3.0)]))
    assert [type(e).__name__ for e in events] == ["InterimSegment", "Segment", "TurnBoundary"]


def test_interim_carries_the_audio_so_far_and_leaves_the_utterance_open():
    seg = make_interim_segmenter()
    feed_all(seg, np.concatenate([speech_pcm(2000, 0.8), silence_pcm(0.15)]))
    assert seg.is_open  # interim は発話を閉じない


def test_interim_audio_is_the_speech_so_far():
    seg = make_interim_segmenter()
    events = feed_all(seg, np.concatenate([speech_pcm(2000, 0.8), silence_pcm(0.15)]))
    interim = events[0]
    assert type(interim).__name__ == "InterimSegment"
    nonzero = interim.pcm[interim.pcm != 0]
    assert nonzero.size > 0 and int(nonzero[0]) == 2000
    assert interim.t_start == pytest.approx(0.0, abs=0.35)  # プリロール込み


def test_interim_not_shorter_than_check_silence_in_frames_is_rejected():
    """ms では違っても切り上げで同じフレーム数に潰れる組合せを弾く。"""
    with pytest.raises(ValueError, match="interim_silence_ms"):
        VoiceSegmenter(
            EnergyVAD(threshold=300),
            sample_rate=SAMPLE_RATE,
            min_silence_ms=100,  # frame_ms=100 なら 1フレーム
            interim_silence_ms=96,  # これも切り上げで 1フレーム
        )



def test_interim_and_forced_close_can_land_on_the_same_frame():
    """max_utterance_s の強制分割と息継ぎが重なると1バッチに2つ出る。

    このとき interim は確定 Segment と同じ音声を**先に** ASR へ通すことになり、
    確定字幕を1回ぶん遅らせる。Pipeline 側がこのケースの interim を落とす根拠。
    """
    seg = VoiceSegmenter(
        EnergyVAD(threshold=300),
        sample_rate=SAMPLE_RATE,
        min_silence_ms=500,
        max_utterance_s=1,  # 1秒で強制分割
        interim_silence_ms=96,
    )
    events = feed_all(seg, np.concatenate([speech_pcm(2000, 0.9), silence_pcm(0.2)]))
    assert [type(e).__name__ for e in events][:2] == ["InterimSegment", "Segment"]


def test_speech_activity_reports_open_and_continuation_once_per_batch():
    seg = make_segmenter()
    assert seg.feed(silence_pcm(0.2)) == []
    first = seg.feed(speech_pcm(2000, 0.3))
    assert sum(isinstance(e, SpeechActivity) for e in first) == 1
    continued = seg.feed(speech_pcm(2000, 0.5))
    assert sum(isinstance(e, SpeechActivity) for e in continued) == 1
    assert not any(isinstance(e, SpeechActivity) for e in seg.feed(silence_pcm(0.8)))
    assert not any(isinstance(e, SpeechActivity) for e in seg.feed(silence_pcm(0.8)))


def test_speech_activity_waits_for_open_and_survives_open_close_in_one_batch():
    seg = VoiceSegmenter(EnergyVAD(300), start_speech_ms=200, min_silence_ms=500)
    assert seg.feed(speech_pcm(2000, 0.1)) == []
    events = seg.feed(np.concatenate([speech_pcm(2000, 0.2), silence_pcm(0.8)]))
    assert [type(e).__name__ for e in events] == ["SpeechActivity", "Segment"]
    assert seg.is_open is False


def test_speech_activity_resumes_same_open_utterance_after_capture_gap():
    seg = make_segmenter()
    assert isinstance(seg.feed(speech_pcm(2000, 0.3))[0], SpeechActivity)
    assert seg.is_open
    assert seg.feed(np.zeros(0, dtype=np.int16)) == []
    assert seg.is_open
    assert isinstance(seg.feed(speech_pcm(2000, 0.3))[0], SpeechActivity)


def test_forced_split_cuts_at_the_breath_before_the_limit():
    """強制分割は上限ちょうどのフレームではなく、直前の息継ぎで切る。

    授業動画の実測: 30秒の上限で語の途中が切られ、次の Segment の文頭の語が別の語に化けた。
    """
    seg = make_segmenter(max_utterance_s=2)
    pcm = np.concatenate([speech_pcm(1000, 1.5), silence_pcm(0.2), speech_pcm(2000, 1.0), silence_pcm(1.0)])
    segments = feed_all(seg, pcm)
    first, second = segments[0], segments[1]
    assert first.forced
    assert 1.5 <= first.pcm.size / SAMPLE_RATE <= 1.7  # 息継ぎの中で切れている
    assert not np.any(first.pcm == 2000)  # 後ろの語は前の Segment に混ざらない
    assert int(second.pcm[second.pcm != 0][0]) == 2000  # 後ろの語は丸ごと次の Segment の頭にある
    assert np.count_nonzero(second.pcm == 2000) == SAMPLE_RATE  # 1サンプルも欠けない


def test_forced_split_without_a_breath_still_respects_the_limit():
    seg = make_segmenter(max_utterance_s=2)
    segments = feed_all(seg, np.concatenate([speech_pcm(1000, 5.0), silence_pcm(1.0)]))
    assert all(s.pcm.size <= 2 * SAMPLE_RATE + SAMPLE_RATE // 10 for s in segments)
    assert sum(np.count_nonzero(s.pcm == 1000) for s in segments) == 5 * SAMPLE_RATE


@pytest.mark.parametrize("tail_s,tail_value", [(0.1, 3000), (0.2, 3000), (0.1, 250), (0.5, 250)])
def test_flush_keeps_continuation_after_forced_split_without_carry(tail_s: float, tail_value: int):
    vad = EnergyVAD(threshold=300, continue_threshold=200)
    seg = VoiceSegmenter(vad, max_utterance_s=1, start_speech_ms=300)
    first_pcm = np.concatenate([speech_pcm(2000, 0.9), speech_pcm(1000, 0.1)])
    tail_pcm = speech_pcm(tail_value, tail_s)

    first, = feed_all(seg, first_pcm)
    assert first.forced
    np.testing.assert_array_equal(first.pcm, first_pcm)
    assert feed_all(seg, tail_pcm) == []

    last = seg.flush()
    assert last is not None, f"{tail_pcm.size} samples after the forced split were lost"
    np.testing.assert_array_equal(last.pcm, tail_pcm)
    assert last.t_start == 1.0
    assert last.t_end == pytest.approx(1.0 + tail_s)
    assert seg.flush() is None


@pytest.mark.parametrize("interruption", ["flush", "reset", "silence"])
def test_interruption_after_forced_split_still_requires_a_new_onset(interruption: str):
    seg = VoiceSegmenter(EnergyVAD(threshold=300), max_utterance_s=1, start_speech_ms=300)
    first_pcm = np.concatenate([speech_pcm(2000, 0.9), speech_pcm(1000, 0.1)])
    first, = feed_all(seg, first_pcm)
    assert first.forced

    if interruption == "flush":
        assert seg.flush() is None
    elif interruption == "reset":
        seg.reset()
    else:
        assert feed_all(seg, silence_pcm(0.1)) == []

    assert seg.feed(speech_pcm(3000, 0.1)) == []
    assert seg.flush() is None


# ---- #265: 独立 Silero ロード・ヒステリシス・末尾無音トリム＆プリロール引き継ぎ・イベントループ隔離 ----


class _FixedProbSession:
    def __init__(self, probs: list[float]) -> None:
        self._probs = list(probs)
        self._index = 0

    def run(self, _outputs: object, inputs: dict[str, np.ndarray]):
        prob = self._probs[self._index] if self._index < len(self._probs) else 0.0
        self._index += 1
        return np.array([[prob]], dtype=np.float32), inputs["h"], inputs["c"]


def test_silero_vad_loads_bundled_onnx_without_faster_whisper():
    with patch.dict(sys.modules, {"faster_whisper": None, "faster_whisper.vad": None}):
        vad = SileroVAD(threshold=0.5, continue_threshold=0.35)
        prob = vad.speech_probability(np.zeros(512, dtype=np.int16))
        assert 0.0 <= prob <= 1.0
        assert vad.is_speech(np.zeros(512, dtype=np.int16)) is False


def test_silero_hysteresis_opens_above_start_and_continues_above_continue_threshold():
    # 0.40 は発話開始閾値(0.5)未満なので立ち上がらない。0.60 で開始後は 0.40 (>0.35) が
    # 発話継続とみなされ、0.30 (<=0.35) が min_silence_ms 分続いて初めて閉じる。
    probs = [0.40, 0.60, 0.40, 0.40, 0.30, 0.30]
    vad = SileroVAD(threshold=0.5, continue_threshold=0.35, session=_FixedProbSession(probs))
    seg = VoiceSegmenter(vad, frame_ms=32, min_silence_ms=64, pre_roll_ms=0, start_speech_ms=0)
    frame = np.full(512, 1000, dtype=np.int16)

    assert seg.feed(frame) == []  # 0.40: 未開始
    assert not seg.is_open
    assert [type(e) for e in seg.feed(frame)] == [SpeechActivity]  # 0.60: 開始
    assert seg.is_open
    assert [type(e) for e in seg.feed(frame)] == [SpeechActivity]  # 0.40: 継続
    assert [type(e) for e in seg.feed(frame)] == [SpeechActivity]  # 0.40: 継続
    assert seg.feed(frame) == []  # 0.30: 無音1
    assert seg.is_open
    closed = [e for e in seg.feed(frame) if isinstance(e, Segment)]  # 0.30: 無音2 → 確定
    assert len(closed) == 1
    assert not seg.is_open
    # 開始フレーム(0.60)と継続2フレーム(0.40 x 2)の計3フレームが発話末尾(t_end)に含まれる
    assert closed[0].t_end == pytest.approx(4 * 0.032)


@pytest.mark.parametrize("noise", [[0.4], [0.8, 0.8]])
def test_noise_during_an_open_segment_does_not_restart_the_silence_wait(noise: list[float]):
    probs = [0.8] * 3 + [0.0] * 11 + noise + [0.0] * 21
    seg = VoiceSegmenter(
        SileroVAD(session=_FixedProbSession(probs)), frame_ms=32, start_speech_ms=96,
        min_silence_ms=500, force_silence_ms=1000,
    )
    frame = np.zeros(512, dtype=np.int16)
    seg.feed(np.tile(frame, 3 + 11 + len(noise)))
    assert seg.feed(np.tile(frame, 4)) == []
    events = seg.feed(frame)  # 物音の前後で無音が合計16フレームになる
    assert [type(e) for e in events] == [Segment]
    assert events[0].t_end == pytest.approx(3 * 0.032)
    assert seg.feed(np.tile(frame, 15)) == []
    assert [type(e) for e in seg.feed(frame)] == [TurnBoundary]


@pytest.mark.parametrize("weak_frames", [1, 2])
def test_short_weak_tail_is_not_transferred_to_the_next_segment(weak_frames: int):
    seg = VoiceSegmenter(
        EnergyVAD(300, continue_threshold=200), frame_ms=32, start_speech_ms=96,
    )
    frames = [1000] * 3 + [0] * 15 + [250] * weak_frames + [0]
    first_pcm = np.repeat(frames, 512).astype(np.int16)
    first, = feed_all(seg, first_pcm)
    np.testing.assert_array_equal(first.pcm, first_pcm)

    next_pcm = np.full(3 * 512, 2000, dtype=np.int16)
    seg.feed(next_pcm)
    second = seg.flush()
    assert second is not None
    np.testing.assert_array_equal(second.pcm, next_pcm)


def test_brief_dip_in_a_weak_ending_keeps_the_last_voiced_timestamp():
    # ゆっくり話した語尾で、1フレームだけ継続閾値を下回った後に2フレーム戻る。
    probs = [0.8] * 3 + [0.325, 0.572, 0.497]
    seg = VoiceSegmenter(
        SileroVAD(session=_FixedProbSession(probs)), frame_ms=32, start_speech_ms=96,
    )
    seg.feed(np.ones(6 * 512, dtype=np.int16))
    closed, = seg.feed(np.zeros(15 * 512, dtype=np.int16))
    assert isinstance(closed, Segment)
    assert closed.t_end == pytest.approx(6 * 0.032)
    assert closed.vad_wait_ms == 15 * 32


@pytest.mark.parametrize("pause,weak", [(0, 1), (15, 3)])
def test_weak_speech_at_the_tail_or_resuming_before_close_is_kept(pause: int, weak: int):
    probs = [0.8] * 3 + [0.0] * pause + [0.4] * weak
    seg = VoiceSegmenter(
        SileroVAD(session=_FixedProbSession(probs)), frame_ms=32, start_speech_ms=96,
    )
    pcm = np.repeat([int(p * 1000) for p in probs], 512).astype(np.int16)
    seg.feed(pcm)
    assert seg.feed(np.zeros(15 * 512, dtype=np.int16)) == []
    closed, = seg.feed(np.zeros(512, dtype=np.int16))
    assert isinstance(closed, Segment)
    assert closed.t_end == pytest.approx(len(probs) * 0.032)
    np.testing.assert_array_equal(closed.pcm[:pcm.size], pcm)


@pytest.mark.parametrize("finish", ["silence", "flush"])
def test_forced_split_does_not_emit_silence_after_the_quietest_frame(finish: str):
    # 16秒の上限までに無声が7枚。最小音量の後にも無声が2枚残る。
    levels = [800] * 493 + [180] * 4 + [1, 180, 180]
    seg = VoiceSegmenter(
        SileroVAD(session=_FixedProbSession([level / 1000 for level in levels])),
        frame_ms=32, start_speech_ms=96, max_utterance_s=16, force_silence_ms=1000,
    )
    pcm = np.repeat(levels, 512).astype(np.int16)
    events = feed_all(seg, pcm)
    if finish == "silence":
        events.extend(feed_all(seg, np.zeros(25 * 512, dtype=np.int16)))
    final = seg.flush()
    if final is not None:
        events.append(final)
    segments = [e for e in events if isinstance(e, Segment)]
    assert [(s.t_start, s.t_end, s.pcm.size) for s in segments] == [(0.0, 15.776, 256000)]
    assert segments[0].forced
    assert segments[0].vad_wait_ms == 224
    np.testing.assert_array_equal(segments[0].pcm, pcm)
    assert [e.at for e in events if isinstance(e, TurnBoundary)] == ([16.8] if finish == "silence" else [])


@pytest.mark.parametrize(
    "prefix",
    [
        [800] * 32 + [0] * 15 + [810] * 2 + [0],
        [800] * 499 + [600, 0],
        [800] * 499 + [0],
        [800] * 493 + [180] * 4 + [1, 180, 180],
    ],
    ids=["silence-deadline", "gap-after-limit", "gap-at-limit", "gap-across-cut"],
)
@pytest.mark.parametrize("strong", [0, 2])
def test_weak_continuation_after_a_brief_dip_at_a_split(prefix: list[int], strong: int):
    levels = prefix + [810] * strong + [400] * 14
    probs = [level / 1000 for level in levels]
    seg = VoiceSegmenter(
        SileroVAD(session=_FixedProbSession(probs)), frame_ms=32, start_speech_ms=96,
        max_utterance_s=16, force_silence_ms=1000,
    )
    pcm = np.repeat(levels + [0] * 32, 512).astype(np.int16)
    events = feed_all(seg, pcm)
    segments = [event for event in events if isinstance(event, Segment)]
    actual = np.concatenate([segment.pcm for segment in segments])
    np.testing.assert_array_equal(actual[actual != 0], pcm[pcm != 0])
    assert [type(event) for event in events] == [Segment, Segment, TurnBoundary]
    assert segments[-1].t_end == pytest.approx(len(levels) * 0.032)
    assert segments[-1].vad_wait_ms == 16 * 32
    assert seg.flush() is None


@pytest.mark.parametrize(
    "prefix", ["H" * 10 + "ZZZZHHZ", "H" * 159 + "Z"], ids=["silence-deadline", "gap-at-limit"],
)
@pytest.mark.parametrize("pre_roll_ms", [0, 240])
def test_short_syllables_across_a_split_keep_their_audio_and_end_time(prefix: str, pre_roll_ms: int):
    frames = prefix + "HHZ" * 10
    pcm = np.repeat([1000 if c == "H" else 0 for c in frames + "Z" * 11], 1600).astype(np.int16)
    seg = VoiceSegmenter(
        EnergyVAD(300), start_speech_ms=300, max_utterance_s=16, force_silence_ms=1000,
        pre_roll_ms=pre_roll_ms,
    )
    events = feed_all(seg, pcm)
    segments = [event for event in events if isinstance(event, Segment)]
    assert sum(np.count_nonzero(s.pcm) for s in segments) == frames.count("H") * 1600
    assert [type(event) for event in events] == [Segment, Segment, TurnBoundary]
    assert segments[-1].t_end == pytest.approx((len(frames) - 1) * 0.1)


@pytest.mark.parametrize("gap", [1, 2, 4, 8, 14])
@pytest.mark.parametrize("pre_roll_ms", [0, 240])
@pytest.mark.parametrize("last", [[], [850] * 6], ids=["end-on-short", "followed-by-speech"])
def test_short_syllables_after_the_limit_survive_subthreshold_gaps(gap, pre_roll_ms, last):
    syllables = [810, 810] + ([0] * gap + [810, 810]) * 4
    levels = [800] * 499 + [0] + syllables + last
    probs = [level / 1000 for level in levels] + [0.0] * 32
    seg = VoiceSegmenter(
        SileroVAD(session=_FixedProbSession(probs)), frame_ms=32, start_speech_ms=96,
        pre_roll_ms=pre_roll_ms, max_utterance_s=16, force_silence_ms=1000,
    )
    pcm = np.repeat(levels + [0] * 32, 512).astype(np.int16)
    events = feed_all(seg, pcm)
    segments = [event for event in events if isinstance(event, Segment)]
    actual = np.concatenate([s.pcm for s in segments])
    np.testing.assert_array_equal(actual[actual != 0], pcm[pcm != 0])
    assert [type(event) for event in events] == [Segment, Segment, TurnBoundary]
    assert segments[0].forced
    assert segments[1].t_end == pytest.approx(len(levels) * 0.032)
    assert segments[1].vad_wait_ms == 16 * 32
    assert seg.flush() is None


def test_short_onset_separates_silent_runs_after_a_forced_split():
    prefix = [800] * 485 + [180] * 14 + [0]
    tail = [810, 810, 0] + [400] * 32
    levels = prefix + tail
    seg = VoiceSegmenter(
        SileroVAD(session=_FixedProbSession([level / 1000 for level in levels])),
        frame_ms=32, start_speech_ms=96, max_utterance_s=16, pre_roll_ms=0,
    )
    pcm = np.repeat(levels, 512).astype(np.int16)
    first, = feed_all(seg, pcm)
    assert first.forced
    last = seg.flush()
    assert last is not None, f"分割後の{len(tail)}フレームが欠落した"
    np.testing.assert_array_equal(last.pcm, pcm[len(prefix) * 512:])
    assert last.t_end == pytest.approx(len(levels) * 0.032)


def test_unrelated_short_sounds_do_not_open_a_new_segment():
    seg = VoiceSegmenter(EnergyVAD(300), start_speech_ms=300, max_utterance_s=16)
    noise = np.repeat([1000, 1000, 0] * 4, 1600).astype(np.int16)
    assert seg.feed(noise) == []
    assert seg.flush() is None


@pytest.mark.parametrize(
    "prefix", [[800] * 32 + [0] * 15 + [800] * 2, [800] * 499], ids=["silence-deadline", "gap-at-limit"],
)
def test_noise_after_a_split_does_not_count_as_a_fresh_onset(prefix: list[int]):
    levels = prefix + [0] + [800, 0] * 4 + [0] * 32 + [400] * 5
    seg = VoiceSegmenter(
        SileroVAD(session=_FixedProbSession([level / 1000 for level in levels])),
        frame_ms=32, start_speech_ms=96, max_utterance_s=16, force_silence_ms=1000,
    )
    events = feed_all(seg, np.repeat(levels, 512).astype(np.int16))
    assert [type(event) for event in events] == [Segment, TurnBoundary]
    assert seg.flush() is None


def test_alternating_single_frames_after_a_forced_split_do_not_open_a_segment():
    seg = VoiceSegmenter(EnergyVAD(300), start_speech_ms=200, max_utterance_s=16)
    frames = [1000] * 159 + [0] + [1000, 0] * 10 + [0] * 5
    events = feed_all(seg, np.repeat(frames, 1600).astype(np.int16))
    assert [event.t_end for event in events] == [15.9]
    assert seg.flush() is None


def test_vad_config_validates_continue_threshold():
    assert VadConfig(engine="energy", threshold=300).continue_threshold is None
    assert VadConfig(engine="silero", threshold=0.5, continue_threshold=0.35).continue_threshold == 0.35
    with pytest.raises(ValueError, match="continue_threshold"):
        VadConfig(engine="silero", threshold=0.5, continue_threshold=0.6)
    with pytest.raises(ValueError, match="0..1"):
        VadConfig(engine="silero", threshold=0.5, continue_threshold=1.2)
    vad = build_frame_vad(VadConfig(engine="silero", threshold=0.5, continue_threshold=0.35))
    assert isinstance(vad, SileroVAD)
    assert vad.continue_threshold == 0.35


def test_trailing_silence_trim_and_preroll_handoff_preserves_immediate_next_onset():
    """自然終了時に末尾無音の後半を削り、直後の次発話のプリロールへ引き継ぐ。"""
    seg = VoiceSegmenter(
        EnergyVAD(300),
        sample_rate=SAMPLE_RATE,
        frame_ms=100,
        min_silence_ms=500,  # 5フレーム無音で閉じる → 後半2フレームをプリロールへ引き継ぎ
        pre_roll_ms=200,     # 2フレーム
    )
    # 発話1 (0.5s) + ちょうど500ms無音 + 直後に発話2 (0.5s) + 500ms無音
    # 無音区間をフレーム単位で識別できるよう 0 値で挟み、位置と長さを直接確認する
    pcm = np.concatenate([
        speech_pcm(1000, 0.5),
        silence_pcm(0.5),
        speech_pcm(2000, 0.5),
        silence_pcm(0.5),
    ])
    segments = [e for e in feed_all(seg, pcm) if isinstance(e, Segment)]
    assert len(segments) == 2
    first, second = segments
    # 発話1: 0.5s 発話 + 0.3s 末尾無音 = 0.8s（0.5s 全量ではなく0.2s削られている）
    assert first.pcm.size == int(0.8 * SAMPLE_RATE)
    assert first.t_end == pytest.approx(0.5)
    # 発話2: 引き継いだ0.2sプリロール + 0.5s 発話 + 0.3s 末尾無音 = 1.0s
    # 開始時刻が発話1の末尾(0.8s)とちょうど接続し、語頭の前に0.2sのプリロールがある
    assert second.t_start == pytest.approx(0.8)
    assert second.pcm.size == int(1.0 * SAMPLE_RATE)
    assert np.all(second.pcm[: int(0.2 * SAMPLE_RATE)] == 0)
    assert int(second.pcm[int(0.2 * SAMPLE_RATE)]) == 2000


def test_pipeline_runs_vad_off_the_event_loop_thread_in_fifo_order():
    """Pipeline の feed_audio / flush_audio は専用 VAD スレッドで直列実行される。"""

    async def scenario() -> None:
        config = AppConfig(vad=VadConfig(engine="energy", threshold=300))
        pipeline = Pipeline(
            Roster(config.limits), config, FakeASREngine(), FakeTranslationEngine(["en"])
        )
        loop_thread = threading.get_ident()
        observed_threads: list[tuple[str, int, str]] = []
        original_feed = pipeline._segmenter.feed
        original_flush = pipeline._segmenter.flush

        def traced_feed(pcm: np.ndarray):
            observed_threads.append(("feed", threading.get_ident(), threading.current_thread().name))
            return original_feed(pcm)

        def traced_flush():
            observed_threads.append(("flush", threading.get_ident(), threading.current_thread().name))
            return original_flush()

        pipeline._segmenter.feed = traced_feed  # type: ignore[method-assign]
        pipeline._segmenter.flush = traced_flush  # type: ignore[method-assign]
        await pipeline.set_accepting_audio(True)
        try:
            await pipeline.feed_audio(speech_pcm(1000, 0.2).tobytes())
            await pipeline.feed_audio(speech_pcm(1000, 0.2).tobytes())
            await pipeline.flush_audio()
        finally:
            await pipeline.stop()

        assert [op for op, _, _ in observed_threads] == ["feed", "feed", "flush"]
        assert all(tid != loop_thread for _, tid, _ in observed_threads)
        assert len({tid for _, tid, _ in observed_threads}) == 1
        assert all(name.startswith("vad") for _, _, name in observed_threads)

    asyncio.run(scenario())


def test_default_config_aligns_max_utterance_and_asr_queue_capacity():
    for cfg in (AppConfig(), load_config(Path(__file__).resolve().parents[2] / "config.yaml")):
        assert 15 <= cfg.vad.max_utterance_s <= 18
        assert 45.0 <= cfg.limits.asr_queue_seconds <= 60.0
        assert cfg.limits.asr_queue_seconds >= 3 * cfg.vad.max_utterance_s
