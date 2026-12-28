"""幻覚フィルタ（plan.md E-04）のユニットテスト。"""

from __future__ import annotations

import json
from itertools import combinations, permutations
from pathlib import Path

import pytest

from server.asr.base import ASRResult
from server.asr.hallucination import hallucination_reason, sanitize_asr_text


def ok_result(text: str = "光合成には日光が必要です。") -> ASRResult:
    return ASRResult(text=text, avg_logprob=-0.3, no_speech_prob=0.05, compression_ratio=1.2)


def test_normal_speech_passes():
    assert hallucination_reason(ok_result()) is None


def test_empty_text_dropped():
    assert hallucination_reason(ASRResult(text="   ")) == "empty"


def test_high_no_speech_prob_dropped():
    result = ASRResult(text="ご視聴", no_speech_prob=0.9)
    assert "no_speech_prob" in (hallucination_reason(result) or "")


def test_high_compression_ratio_dropped():
    result = ASRResult(text="あああああああああ", compression_ratio=3.5, avg_logprob=-0.3)
    assert "compression_ratio" in (hallucination_reason(result) or "")


def test_low_avg_logprob_dropped():
    result = ASRResult(text="うにゃむにゃ", avg_logprob=-1.8)
    assert "avg_logprob" in (hallucination_reason(result) or "")


@pytest.mark.parametrize(
    "text",
    [
        "ご視聴ありがとうございました",
        "ご視聴ありがとうございました。",
        " ご視聴、ありがとうございました！ ",
        "チャンネル登録お願いします",
    ],
)
def test_known_hallucination_phrases_dropped(text: str):
    # 信頼度メトリクスが正常でも既知フレーズは破棄する
    assert hallucination_reason(ok_result(text)) == "known_phrase"


def test_phrase_inside_longer_speech_passes():
    # 実際の授業発話に含まれる場合（完全一致でない）は落とさない
    text = "今日の授業はここまでです。ご視聴ありがとうございましたと言うのはテレビの話です。"
    assert hallucination_reason(ok_result(text)) is None


class TestEngineAgnosticHallucinationFilter:
    """Whisper メトリクスを持たないエンジン（Haas ONNX 等）向けのテキスト基準遮断（#269）。"""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("光合成 <unk> について", "光合成 について"),
            ("光合成[UNK]について", "光合成について"),
            ("実験\ufffdの結果⁇です", "実験の結果です"),
            ("  <unk> [unk] \ufffd ⁇  ", ""),
        ],
    )
    def test_sanitize_asr_text_removes_unknown_tokens(self, raw: str, expected: str):
        assert sanitize_asr_text(raw) == expected

    @pytest.mark.parametrize("text", ["<unk>", "[UNK] \ufffd", "⁇"])
    def test_unknown_token_only_is_dropped_as_empty(self, text: str):
        assert hallucination_reason(ASRResult(text=text)) == "empty"

    @pytest.mark.parametrize("text", ["。。。", "！？…", "---", "「」", "・…・"])
    def test_symbol_only_text_is_dropped(self, text: str):
        assert hallucination_reason(ASRResult(text=text)) == "symbol_only"

    @pytest.mark.parametrize(
        "text",
        [
            "ああああああああああ",
            "ーーーーーーーーーー",
            "はい。はい。はい。はい。はい。はい。",
            "えーえーえーえーえーえー",
        ],
    )
    def test_repetition_loop_is_dropped_without_whisper_metrics(self, text: str):
        assert hallucination_reason(ASRResult(text=text)) == "repetition_loop"

    @pytest.mark.parametrize(
        "text",
        [
            "1番から順に、" + "丸、" * 10 + "バツ、丸、バツ、最後だけ理由を書いてください。",
            "丸、" * 6 + "バツ。",
            "丸" * 6 + "、バツ。",
            "丸" * 6 + "バツ。",
            "右左" * 6 + "、止まれ。",
            "右左" * 6 + "止まれ。",
            "走り出すよ、" + "右左" * 9 + "。",
            "ドドドドド、ドドドドド、次はレに移ります。",
            "丸、" * 15 + "バツ。",
            "ド、ドド、ドドド、ドドドド。",
            "ド、ドド、ドドド、ドドドド、ドドド、ドド、ド。",
            "ド、ドド、ドドド、ドドドド、ドドドド、ドドド、ドド、ド。",
            "タン、タンタン、タンタンタン、タンタン、タン。",
            "タン、タンタン、タンタンタン、タンタンタン、タンタン、タン。",
            "ラララ、ララ、ラ、ラ、ララ、ラララ。",
            "ララララ、ラララ、ララ、ラ。",
            "今度は、ド、ドド、ドドド、ドドドド。次は逆に弾いてください。",
            "右、左、" * 6 + "止まれ。",
            "右、左、" * 12 + "止まれ。",
            "丸、" * 6 + "バツ、" + "丸、" * 6 + "三角。",
            "1、2、" * 8 + "止まれ。",
        ],
    )
    def test_counted_drills_with_distinct_answers_or_instructions_pass(self, text: str):
        assert hallucination_reason(ASRResult(text=text), audio_s=14.0) is None

    @pytest.mark.parametrize(
        "text",
        ["ドド、ド、ドドドド、ドドド。", "十二、十、二十、二、十二、十、二、十二。"],
        ids=["rhythm", "answers"],
    )
    def test_distinct_items_survive_even_if_removing_pauses_creates_a_loop(self, text: str):
        assert hallucination_reason(ASRResult(text=text), audio_s=4.0) is None

    @pytest.mark.parametrize("beat", ["ド", "タン", "右左"])
    @pytest.mark.parametrize("separator", ["、", "。", " ", "・"])
    def test_all_four_beat_orders_pass_but_looping_the_whole_drill_does_not(self, beat, separator):
        for order in permutations(range(1, 5)):
            drill = separator.join(beat * count for count in order) + "。"
            assert hallucination_reason(ASRResult(text=drill), audio_s=4.0) is None, order
            assert hallucination_reason(ASRResult(text=drill * 3), audio_s=12.0) == "repetition_loop", order

    @pytest.mark.parametrize(
        "a, b",
        [("A", "B"), ("Ａ", "Ｂ"), ("x", "y"), ("A", "2"), ("エー", "ビー"), ("えー", "びー"), ("左", "右")],
    )
    @pytest.mark.parametrize("separator", ["、", "・", " "])
    @pytest.mark.parametrize("whole_positions", list(combinations(range(6), 3)))
    def test_answer_labels_are_compared_as_items_before_rejecting_a_loop(
        self, a, b, separator, whole_positions
    ):
        # 「AB」と「A、B」を各3組置く全20通り。交互に並ぶ2通りだけが項目単位でも反復する。
        groups = [a + b if i in whole_positions else a + separator + b for i in range(6)]
        text = separator.join(groups) + "。"
        expected = "repetition_loop" if whole_positions in ((0, 2, 4), (1, 3, 5)) else None
        assert hallucination_reason(ASRResult(text=text), audio_s=6.0) == expected
        for suffix in ("", groups[0] + "。"):
            loop = text * 2 + suffix
            assert hallucination_reason(ASRResult(text=loop), audio_s=10.0) == "repetition_loop"

    @pytest.mark.parametrize(
        "a, b", [("A", "B"), ("エー", "ビー"), ("えー", "びー"), ("左", "右"), ("ド", "レ")]
    )
    @pytest.mark.parametrize(
        "order, expected",
        [
            ("AB、A、BA、B、AB、AB、AB。", None),
            ("AB、A、B、A、BA、B、AB、AB。", None),
            ("AB、A、BA、B、AB、A、B、AB。", None),
            ("AB、A、BA、B、AB、A、BA、B。", "repetition_loop"),
        ],
    )
    def test_reversed_answer_labels_keep_their_item_boundaries(self, a, b, order, expected):
        text = order.translate(str.maketrans({"A": a, "B": b}))
        assert hallucination_reason(ASRResult(text=text), audio_s=6.0) == expected
        for suffix in ("", a + b + "。"):
            loop = text * 2 + suffix
            assert hallucination_reason(ASRResult(text=loop), audio_s=12.0) == "repetition_loop"

    @pytest.mark.parametrize("digit", list("二三四五六七八九"))
    def test_answer_lists_can_differ_even_with_only_two_item_lengths(self, digit):
        answers = "十二、十、二十、二、十二、十、二、十二。".replace("二", digit)
        assert hallucination_reason(ASRResult(text=answers), audio_s=4.0) is None

    @pytest.mark.parametrize("separator", ["、", "，", "。", "・", " "])
    @pytest.mark.parametrize(
        "answers",
        [
            ("十二", "十二", "十", "二十", "二", "十二", "十二"),
            ("十三", "十", "三十", "三", "十三", "十三", "十", "三"),
        ],
        ids=["both-ends", "middle"],
    )
    def test_adjacent_equal_answers_do_not_make_the_list_a_loop(self, answers, separator):
        text = separator.join(answers) + "。"
        assert hallucination_reason(ASRResult(text=text), audio_s=4.0) is None
        for ending in ("", answers[0] + "。"):
            loop = text * 2 + ending
            assert hallucination_reason(ASRResult(text=loop), audio_s=9.0) == "repetition_loop"

    @pytest.mark.parametrize(
        ("ending", "reason"),
        [("タン。", "repetition_loop"), ("タン、タンタン。", "repetition_loop"), ("タンタンタンタン。", None)],
        ids=["one-more-item", "two-more-items", "new-beat"],
    )
    def test_partial_drill_loop_is_dropped_unless_the_rhythm_changes(self, ending, reason):
        text = "タン、タンタン、タンタンタン、" * 4 + ending
        assert hallucination_reason(ASRResult(text=text), audio_s=12.0) == reason

    def test_opening_beat_distinguishes_a_drill_from_a_loop(self):
        for first, a, b in permutations((1, 2, 3)):
            text = "、".join("タン" * count for count in (first, a, b, a, b, a)) + "。"
            assert hallucination_reason(ASRResult(text=text), audio_s=6.0) is None, first

    @pytest.mark.parametrize("text", [
        "はい、" * 6, "左、右、" * 8, "ド、" * 12, "ド、ドド、" * 7,
        "はい、" * 4 + "はいはい、" + "はい、" * 5,
        "はい。" * 4 + "はいはい。" + "はい。" * 5,
        "あ、あ、あ、ああ、あ、あ、あ、あ、あ。",
        "ド、ドド、ドドド、ドドド、ドドド、ドド、ド。",
        "ド、ドド、ドド、ドドド、ドド、ド。",
        "は、いは、いはい、はいは、いは、い。",
        "そうですね。" * 7 + "そうです。",
        "右左" * 6 + "右。",
    ])
    def test_the_same_short_drill_on_a_loop_is_still_rejected(self, text: str):
        assert hallucination_reason(ASRResult(text=text), audio_s=14.0) == "repetition_loop"

    def test_text_compression_ratio_catches_long_repeated_phrase_without_whisper_metrics(self):
        reason = hallucination_reason(ASRResult(text="次のページを見てください。" * 5))
        assert reason is not None
        assert "text_compression_ratio" in reason

    def test_different_numbers_in_the_same_sentence_pattern_are_not_a_loop(self):
        text = "".join(f"ここが東経{degrees}度です。" for degrees in range(15, 91, 15))
        assert hallucination_reason(ASRResult(text=text), audio_s=14.0) is None
        assert "chars_per_second" in (hallucination_reason(ASRResult(text=text), audio_s=0.4) or "")

    @pytest.mark.parametrize(
        "sentence",
        ["ここが東経{degrees}度ではありません。", "東経{degrees}度では世界標準時より{hours}時間進んでいます。"],
    )
    def test_numbered_list_after_an_introduction_passes(self, sentence: str):
        text = "次を見ましょう。" + "".join(
            sentence.format(degrees=15 * i, hours=i) for i in range(1, 7)
        )
        assert hallucination_reason(ASRResult(text=text), audio_s=16.0) is None

    @pytest.mark.parametrize(
        "text",
        [
            "".join(
                f"{i}番の答えは{answer}です"
                for i, answer in enumerate(("丸", "丸", "バツ", "バツ", "丸", "丸", "バツ"), 8)
            ),
            "".join(f"ここが東経{i}度です。" for i in range(15, 91, 15)) + "以上です。",
            "".join(
                f"{city}の面積を確認してください。"
                for city in ("札幌", "青森", "秋田", "山形", "盛岡", "仙台", "福島")
            ),
        ],
        ids=["answers", "closing-remarks", "cities"],
    )
    def test_compressible_sentences_with_distinct_content_pass(self, text: str):
        assert hallucination_reason(ASRResult(text=text), audio_s=16.0) is None
        assert "chars_per_second" in (hallucination_reason(ASRResult(text=text), audio_s=0.4) or "")

    def test_repeated_answers_with_a_short_intro_are_still_a_loop(self):
        text = "では、" + "8番の答えは丸です。" * 6
        assert "text_compression_ratio" in (hallucination_reason(ASRResult(text=text)) or "")

    @pytest.mark.parametrize(
        "text",
        ["いえいえいえ、次を見てください。" * 3, "111番の答えは丸です。" * 5 + "以上です。"],
    )
    def test_repeated_phrase_can_itself_start_with_repetition(self, text: str):
        assert "text_compression_ratio" in (hallucination_reason(ASRResult(text=text)) or "")

    @pytest.mark.parametrize("phrase", ["ここが東経15度です。", "ここが東経15度です。ここが東経30度です。"])
    def test_repeating_the_same_numbers_is_still_a_loop(self, phrase: str):
        assert hallucination_reason(ASRResult(text=phrase * 6), audio_s=14.0) is not None

    def test_extreme_chars_per_second_is_dropped(self):
        text = "光合成には日光と水と二酸化炭素が必要です。"
        long_burst = text + "葉緑体で行われます。"
        reason = hallucination_reason(ASRResult(text=long_burst), audio_s=0.4)
        assert reason is not None
        assert "chars_per_second" in reason
        assert hallucination_reason(ASRResult(text=long_burst), audio_s=3.0) is None

    def test_large_number_digits_are_not_falsely_flagged_as_repetition(self):
        assert hallucination_reason(ASRResult(text="人口は約10000000000人になる計算です。")) is None

    def test_zero_false_positives_on_classroom_fixtures(self):
        fixtures = Path(__file__).resolve().parents[1] / "fixtures"
        corpus = json.loads((fixtures / "ja_corpus.json").read_text(encoding="utf-8"))
        corpus_texts = [
            seg["text"]
            for clip in corpus["clips"]
            for seg in clip.get("segments", [])
        ]
        sentence_texts = [
            line.strip()
            for line in (fixtures / "ja_sentences.txt").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        all_texts = [*corpus_texts, *sentence_texts, "".join(sentence_texts)]
        for text in all_texts:
            # 現実的な発話長（約7文字/秒）で全件通過すること
            audio_s = max(0.5, len(text) / 7.0)
            assert hallucination_reason(ASRResult(text=text), audio_s=audio_s) is None, text
