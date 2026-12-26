"""Exhaustively check PCM conservation across bounded VoiceSegmenter splits."""

from __future__ import annotations

import argparse
import itertools
import json
import runpy
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
VAD_SOURCE = ROOT / "server/audio/vad.py"
SYNC_COMMIT = "5cb0687de6eb0a9641beed2e7a16e6f486628bdb"
AMPLITUDE = {"s": 0, "q": 1000, "v": 2000}
SAMPLE_RATE = 8
FRAME_SAMPLES = 2
LIMIT_SAMPLES = SAMPLE_RATE
MAX_FRAMES = 8
# 1秒の上限は32枚目。無声が7枚続く例では最小音量を無声の途中と最後の音声に置く。
SPLIT_PREFIXES = {
    "natural": ("hhh" + "s" * 15 + "hhs", 3),
    "gap_at_limit": ("h" * 31 + "s", 31),
    "gap_after_limit": ("h" * 31 + "qs", 32),
    "gap_across_cut": ("h" * 25 + "llllsll", 25),
    "gap_after_voiced_cut": ("h" * 24 + "v" + "l" * 7, 25),
    **{f"gap_{n}_at_limit": ("h" * (32 - n) + "l" * (n - 1) + "s", 32 - n) for n in range(2, 16)},
}
SPLIT_NOISE = (
    "", "h", "hh", "ww", "hshsh", "wswsw", "h" + "s" * 15 + "h",
    "hh" + "s" * 16 + "hh", "hh" + "s" * 16 + "www",
)


def make_pcm(frames: str) -> np.ndarray:
    pcm = []
    for index, frame in enumerate(frames):
        amplitude = AMPLITUDE[frame] + 2 * index
        pcm.extend((amplitude, -amplitude - 1))
    return np.array(pcm, dtype=np.int16)


def check_case(vad, frames: str, cuts: tuple[int, ...], *, tail: bool) -> dict | None:
    pcm = make_pcm(frames)
    wire_pcm = np.append(pcm, np.int16(3000)) if tail else pcm
    segmenter = vad["VoiceSegmenter"](
        vad["EnergyVAD"](), sample_rate=SAMPLE_RATE, frame_ms=250,
        max_utterance_s=1, min_silence_ms=750, pre_roll_ms=500,
    )
    segment_type = vad["Segment"]
    segments = []
    for chunk in np.split(wire_pcm, cuts):
        segments.extend(event for event in segmenter.feed(chunk) if isinstance(event, segment_type))
    final = segmenter.flush()
    if final is not None:
        segments.append(final)
    duplicate = segmenter.flush()

    if frames[1:4] == "sss":
        # Three quiet frames close the first segment. Two stay with it and
        # one becomes pre-roll for the immediately following utterance.
        expected = (3 * FRAME_SAMPLES, False, 750)
        actual = (segments[0].pcm.size, segments[0].forced, segments[0].vad_wait_ms) if segments else None
        if actual != expected:
            return dict(property="silence_handoff", expected=expected, actual=actual)
    consumed = 0
    for index, segment in enumerate(segments):
        end = consumed + segment.pcm.size
        expected_start = consumed / SAMPLE_RATE
        expected_pcm = pcm[consumed:end]
        if segment.t_start != expected_start or not np.array_equal(segment.pcm, expected_pcm):
            return dict(
                property="pcm_partition", segment=index + 1,
                expected=dict(start=expected_start, pcm=expected_pcm.tolist()),
                actual=dict(start=segment.t_start, pcm=segment.pcm.tolist()),
            )
        if not 0 < segment.pcm.size <= LIMIT_SAMPLES or segment.pcm.size % FRAME_SAMPLES:
            return dict(property="segment_size", segment=index + 1,
                        expected=list(range(FRAME_SAMPLES, LIMIT_SAMPLES + 1, FRAME_SAMPLES)),
                        actual=segment.pcm.size)
        consumed = end
    if consumed != pcm.size:
        return dict(property="pcm_partition", expected=pcm.tolist(), actual=pcm[:consumed].tolist())
    if duplicate is not None:
        return dict(property="pcm_partition", expected="second flush returns None",
                    actual=duplicate.pcm.tolist())
    return None


def hysteresis(vad, probabilities):
    adapter = vad["SileroVAD"](0.5, continue_threshold=0.35, session=object())
    segmenter = vad["VoiceSegmenter"](adapter, frame_ms=32, min_silence_ms=64, pre_roll_ms=0)
    quiet = 0
    opened = False
    with patch.object(adapter, "speech_probability", side_effect=probabilities):
        for index, probability in enumerate(probabilities):
            speech = probability > (0.35 if opened else 0.5)
            quiet = quiet + 1 if opened and not speech else 0
            opened = speech or (opened and quiet < 2)
            events = segmenter.feed(np.zeros(512, dtype=np.int16))
            activity = any(isinstance(e, vad["SpeechActivity"]) for e in events)
            if (activity, segmenter.is_open) != (speech, opened):
                return dict(property="hysteresis", probabilities=probabilities[:index + 1],
                            expected=[speech, opened], actual=[activity, segmenter.is_open])
    return None


def probability_segments(vad, probabilities, pcm, *, limit=16, pre_roll=240):
    adapter = vad["SileroVAD"](0.5, continue_threshold=0.35, session=object())
    segmenter = vad["VoiceSegmenter"](
        adapter, frame_ms=32, min_silence_ms=500, start_speech_ms=96, max_utterance_s=limit,
        pre_roll_ms=pre_roll,
    )
    with patch.object(adapter, "speech_probability", side_effect=probabilities):
        return [event for event in segmenter.feed(pcm) if isinstance(event, vad["Segment"])]


def weak_continuation(vad, probability, length):
    # 32枚目が最小音量なので、強制分割時に次区間へ繰り越すフレームはない。
    levels = [0.8] * 32 + [probability] * length + [0.0] * 16
    pcm = np.repeat(np.array([800] * 31 + [600] + [400] * length + [0] * 16, np.int16), 512)
    segments = probability_segments(vad, levels, pcm, limit=1)
    expected = [32 * 512, length * 512]
    actual = [int(np.count_nonzero(segment.pcm)) for segment in segments]
    if (actual != expected or not segments[0].forced or segments[1].forced
            or not np.array_equal(np.concatenate([s.pcm for s in segments])[:sum(expected)],
                                  pcm[:sum(expected)])):
        return dict(property="weak_continuation", probability=probability, length=length,
                    expected=expected, actual=actual)
    return None


def interrupted_silence(vad, gap, length, probability):
    # 3枚未満の再開では無音待ちをリセットしない。最後の弱音は前の区間に残す。
    after = 16 if length >= 3 else 16 - gap
    levels = [0.8] * 3 + [0.0] * gap + [probability] * length + [0.0] * after
    pcm = np.repeat(np.array([800] * 3 + [0] * gap + [400] * length + [0] * after, np.int16), 512)
    segments = probability_segments(vad, levels, pcm)
    expected_end = 3 + gap + length if length >= 3 or gap < 3 else 3
    expected = [(length * 512, expected_end * 32, (len(levels) - expected_end) * 32)]
    actual = [(int(np.count_nonzero(s.pcm == 400)), round(s.t_end * 1000), s.vad_wait_ms)
              for s in segments]
    if actual != expected:
        return dict(property="interrupted_silence", gap=gap, length=length, probability=probability,
                    expected=expected, actual=actual)
    return None


def split_resume(vad, boundary, tail, pre_roll, limit=1):
    prefix, first_end = SPLIT_PREFIXES[boundary]
    if limit == 2 and boundary != "natural":
        # 2秒では63枚目が上限。後続の発話の途中に別の強制分割が来ない長さを使う。
        prefix = "h" * 31 + prefix
        first_end += 31
    signals = {"h": (800, 0.8), "q": (600, 0.6), "w": (400, 0.4),
               "l": (180, 0.18), "s": (0, 0.0), "v": (1, 0.4)}
    levels, probabilities = zip(*(signals[c] for c in prefix + tail + "s" * 16))
    pcm = np.repeat(np.array(levels, np.int16), 512)
    segments = probability_segments(vad, probabilities, pcm, limit=limit, pre_roll=pre_roll)
    expected = [(boundary != "natural", (len(prefix) - prefix.count("s")) * 512, first_end * 32)]
    if tail not in SPLIT_NOISE:
        expected.append((False, (len(tail) - tail.count("s")) * 512, (len(prefix) + len(tail)) * 32))
    actual = [(s.forced, int(np.count_nonzero(s.pcm)), round(s.t_end * 1000)) for s in segments]
    if actual != expected:
        return dict(property="split_resume", boundary=boundary, tail=tail, pre_roll=pre_roll, limit=limit,
                    expected=expected, actual=actual)
    return None


def check(vad) -> dict:
    weak = list(itertools.product((0.36, 0.4, 0.5), range(1, 17)))
    for args in weak:
        violation = weak_continuation(vad, *args)
        if violation:
            return dict(status="FAIL", violation=violation)
    gaps = list(itertools.product(range(1, 16), range(1, 5), (0.4, 0.7)))
    for args in gaps:
        violation = interrupted_silence(vad, *args)
        if violation:
            return dict(status="FAIL", violation=violation)
    tails = [*SPLIT_NOISE, "hhshhshh"]
    tails += ["h" * strong + "w" * (length - strong) for strong in range(3) for length in range(3, 15)]
    resumptions = list(itertools.product(SPLIT_PREFIXES, tails, (0, 240)))
    # 短い語頭の前後はそれぞれ15枚まで無声でも、連続16枚の無音にはならない。
    short_syllables = [("hh" + "s" * gap) * 2 + "hh" for gap in range(2, 16)]
    short_syllables += ["hh" + "s" * gap + "www" for gap in range(1, 16)]
    resumptions.extend(itertools.product(SPLIT_PREFIXES, short_syllables, (0, 240), (2,)))
    for args in resumptions:
        violation = split_resume(vad, *args)
        if violation:
            return dict(status="FAIL", violation=violation)
    levels = (0.35, 0.4, 0.5, 0.6)
    for probabilities in itertools.product(levels, repeat=5):
        violation = hysteresis(vad, probabilities)
        if violation:
            return dict(status="FAIL", violation=violation)
    scenarios = 0
    inputs_at_or_above_limit = 0
    for size in range(1, MAX_FRAMES + 1):
        for symbols in itertools.product(AMPLITUDE, repeat=size):
            frames = "".join(symbols)
            if frames[0] == "s" or frames[-1] == "s":
                continue
            if "sss" in frames and not (frames[1:4] == "sss" and frames[4] != "s"):
                continue
            if size * FRAME_SAMPLES >= LIMIT_SAMPLES:
                inputs_at_or_above_limit += 1
            for tail in (False, True):
                samples = size * FRAME_SAMPLES + tail
                interior = range(1, samples)
                partitions = [(), *((cut,) for cut in interior)]
                if samples > 2:
                    partitions.append(tuple(interior))
                for cuts in partitions:
                    scenarios += 1
                    violation = check_case(vad, frames, cuts, tail=tail)
                    if violation is not None:
                        return dict(status="FAIL", scenarios=scenarios, violation=dict(
                            frames=frames, cuts=cuts, tail=tail, **violation,
                        ))
    return dict(status="PASS", scenarios=scenarios, inputs_at_or_above_limit=inputs_at_or_above_limit,
                hysteresis_cases=len(levels) ** 5, continuation_cases=len(weak),
                interrupted_silence_cases=len(gaps), split_resume_cases=len(resumptions))


def mutation_check(vad) -> list[dict]:
    mutations = (
        ("ignore_continuation", "hysteresis", (0.6, 0.4), (),
         "self._detect_speech(frame, continuing)",
         "self._detect_speech(frame, False)"),
        ("reset_after_force", "weak_continuation", (0.4, 2), (),
         "continuing = self._trailing_silence < self._silence_frames_to_close", "continuing = bool(self._frames)"),
        ("restart_silence", "interrupted_silence", (8, 1, 0.4), (),
         "if confirmed:", "if speech:"),
        ("carry_only_silence", "split_resume", ("gap_across_cut", "", 240), (),
         "if len(carried) <= self._trailing_silence:", "if not carried:"),
        ("carry_after_voiced_cut", "split_resume", ("gap_after_voiced_cut", "", 0), (),
         "if len(carried) <= self._trailing_silence:", "if len(carried) < self._trailing_silence:"),
        ("forget_natural_dip", "split_resume", ("natural", "www", 240), (),
         "keep_continuation=forced or self._speech_before_dip > 0", "keep_continuation=forced"),
        ("forget_dip_at_limit", "split_resume", ("gap_at_limit", "hhwww", 240), (),
         "keep_continuation=forced or self._speech_before_dip > 0", "keep_continuation=not self._trailing_silence"),
        ("forget_dip_after_limit", "split_resume", ("gap_after_limit", "www", 240), (),
         "continuing = self._trailing_silence < self._silence_frames_to_close",
         "continuing = bool(self._frames) or not self._trailing_silence"),
        ("drop_first_syllable", "split_resume", ("natural", "hhsshhsshh", 0), (),
         "maxlen=self._opening_frames + self._silence_frames_to_close - 1",
         "maxlen=self._opening_frames"),
        ("forget_short_speech", "split_resume", ("gap_at_limit", "hhsshhsshh", 240), (),
         "if self._trailing_silence >= self._silence_frames_to_close:",
         "if self._dip_frames or self._trailing_silence >= self._silence_frames_to_close:"),
        ("combine_silent_runs", "split_resume", ("gap_15_at_limit", "hhswww", 0, 2), (),
         "self._trailing_silence = 0\n            if continuing:", "pass\n            if continuing:"),
        ("keep_expired_onset", "split_resume", ("gap_at_limit", "hh" + "s" * 16 + "hh", 0), (),
         "if self._trailing_silence >= self._silence_frames_to_close:",
         "if self._trailing_silence > self._silence_frames_to_close:"),
        ("open_on_noise", "split_resume", ("gap_at_limit", "hshsh", 240), (),
         "if self._trailing_silence and not confirmed:", "if not continuing and not confirmed:"),
        ("move_weak_tail", "interrupted_silence", (15, 1, 0.4), (),
         "self._trailing_silence // 2", "self._silence_run // 2"),
        ("lose_end_time", "interrupted_silence", (1, 2, 0.4), (),
         "if self._silence_run < self._speech_frames_to_open:", "if not self._silence_run:"),
        ("keep_all_silence", "silence_handoff", "vsssv", (),
         "handoff = min(self._trailing_silence // 2, self._pre_roll_frames)", "handoff = 0"),
        ("discard_handoff", "pcm_partition", "vsssv", (),
         "self._pre_roll.extend(handoff_frames)", "pass"),
        ("drop_carry", "pcm_partition", "vvsvv", (),
         "self._frames = carried", "self._frames = []"),
        ("duplicate_carry", "pcm_partition", "vvsvv", (),
         "carried = self._frames[keep:]", "carried = self._frames[keep - 1:]"),
        ("drop_chunk_remainder", "pcm_partition", "vv", (1,),
         "np.concatenate([self._pending, pcm]) if self._pending.size else pcm", "pcm"),
        ("drop_pre_roll", "pcm_partition", "vvvqsv", (),
         "opening = list(self._pre_roll)", "opening = [self._pre_roll[-1]]"),
        ("raise_split_limit", "segment_size", "vvvvv", (),
         "self._offset - self._utt_start_sample < self._max_samples",
         "self._offset - self._utt_start_sample < self._max_samples * 2"),
        ("drop_flush_output", "pcm_partition", "v", (),
         "return segment\n\n    def reset", "return None\n\n    def reset"),
    )
    source = VAD_SOURCE.read_text(encoding="utf-8")
    results = []
    for name, property_name, frames, cuts, original, broken in mutations:
        def witness(module):
            if property_name == "hysteresis":
                return hysteresis(module, frames)
            if property_name == "weak_continuation":
                return weak_continuation(module, *frames)
            if property_name == "interrupted_silence":
                return interrupted_silence(module, *frames)
            if property_name == "split_resume":
                return split_resume(module, *frames)
            return check_case(module, frames, cuts, tail=False)

        if witness(vad) is not None:
            raise RuntimeError(f"mutation witness fails on original code: {name}")
        if source.count(original) != 1:
            raise RuntimeError(f"mutation site changed: {name}")
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix="vad-segmentation-", suffix=".py",
            delete_on_close=False,
        ) as scratch:
            scratch.write(source.replace(original, broken))
            scratch.close()
            mutant = runpy.run_path(scratch.name)
        violation = witness(mutant)
        if violation is None or violation["property"] != property_name:
            raise RuntimeError(f"mutation missed {property_name}: {name}: {violation}")
        if witness(vad) is not None:
            raise RuntimeError(f"restored witness failed: {name}")
        results.append(dict(name=name, frames=frames, cuts=cuts, detected=True, restored_status="PASS",
                            violation=violation))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mutation-check", action="store_true")
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    from server.audio import vad

    result = check(vars(vad))
    if args.mutation_check and result["status"] == "PASS":
        result["mutations"] = mutation_check(vars(vad))
    print(json.dumps(dict(sync_commit=SYNC_COMMIT, **result), indent=2))
    return int(result["status"] == "FAIL")


if __name__ == "__main__":
    raise SystemExit(main())
