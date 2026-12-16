"""Segment → Turn の連結（#27 / server/turn/assembler.py）のユニットテスト。

TurnAssembler はタイマーを持たないので、入力列だけで挙動が決まる。
`simple` が **#27 以前と完全に同一**であること（1 Segment = 1 Turn）が最重要。
"""

from __future__ import annotations

import pytest

from server.turn.assembler import TurnAssembler, TurnPart, join_turn_texts
from server.turn.boundary import SurfaceBoundaryClassifier


def part(
    text: str,
    *,
    t_start: float = 0.0,
    t_end: float = 1.0,
    asr_ms: int = 100,
    forced: bool = False,
) -> TurnPart:
    return TurnPart(
        text=text,
        t_start=t_start,
        t_end=t_end,
        asr_ms=asr_ms,
        closed_at=t_end,
        audio_s=t_end - t_start,
        forced=forced,
    )


def make(strategy: str = "morph", **kwargs) -> TurnAssembler:
    return TurnAssembler(SurfaceBoundaryClassifier(), strategy=strategy, **kwargs)


class TestSimpleStrategy:
    """既定。#27 以前と同じ「Segment 1つ = 字幕カード1枚」。"""

    def test_every_segment_becomes_its_own_turn(self):
        asm = make("simple")
        for text in ("この化学反応式の左側と右側で", "原子の数が同じです。", "はい"):
            turn = asm.add_segment(part(text))
            assert turn is not None
            assert turn.text == text
            assert turn.parts == 1
            assert not turn.merged
        assert not asm.has_pending

    def test_boundary_is_a_no_op(self):
        asm = make("simple")
        asm.add_segment(part("はい"))
        assert asm.on_boundary() is None  # 保留が無いので何も出ない


class TestMorphConfirmsImmediately:
    """StrongEnd / PredicateEnd は次を待たずに確定する（遅延を伸ばさない）。"""

    @pytest.mark.parametrize(
        "text",
        ["原子の数が同じになっていることを確認しましょう。", "昨日の実験の結果を発表してもらいます"],
    )
    def test_sentence_end_confirms_without_waiting(self, text):
        asm = make()
        turn = asm.add_segment(part(text))
        assert turn is not None
        assert turn.reason in ("strong_end", "predicate_end")
        assert not asm.has_pending


class TestMorphMerges:
    def test_particle_tail_waits_and_merges_with_next_segment(self):
        """#24 実測の rate-slow-b: `…右側で` / `原子の数が…` が1枚に戻る。"""
        asm = make()
        assert asm.add_segment(part("この化学反応式の左側と右側で", t_end=3.87)) is None
        assert asm.has_pending
        turn = asm.add_segment(
            part("原子の数が同じになっていることを確認しましょう。", t_start=4.38, t_end=8.83)
        )
        assert turn is not None
        assert turn.text == "この化学反応式の左側と右側で原子の数が同じになっていることを確認しましょう。"
        assert turn.parts == 2 and turn.merged
        assert turn.t_start == 0.0 and turn.t_end == 8.83

    def test_asr_ms_and_audio_are_summed_over_the_merged_segments(self):
        asm = make()
        asm.add_segment(part("この部分がですね", t_start=0.0, t_end=1.0, asr_ms=1200))
        turn = asm.add_segment(part("大事です。", t_start=1.4, t_end=2.4, asr_ms=1100))
        assert turn is not None
        assert turn.asr_ms == 2300
        assert turn.audio_s == pytest.approx(2.0)

    def test_delay_origin_is_the_last_segment(self):
        """delay_ms の起点は連結の**最後**。先頭にすると連結ぶんが遅延に化ける。"""
        asm = make()
        asm.add_segment(part("はい", t_start=0.0, t_end=0.4))
        turn = asm.add_segment(part("始めます。", t_start=1.0, t_end=2.0))
        assert turn is not None and turn.closed_at == 2.0


class TestMorphBoundary:
    def test_boundary_confirms_a_held_turn(self):
        """文法が「継続」でも、無音が force_silence_ms に達したら切る。"""
        asm = make()
        assert asm.add_segment(part("はい")) is None
        turn = asm.on_boundary()
        assert turn is not None
        assert turn.text == "はい" and turn.reason == "boundary"
        assert not asm.has_pending

    def test_boundary_without_pending_returns_nothing(self):
        assert make().on_boundary() is None

    def test_flush_confirms_a_held_turn(self):
        asm = make()
        asm.add_segment(part("この部分がですね"))
        turn = asm.flush()
        assert turn is not None and turn.reason == "flush"
        assert make().flush() is None


class TestMergeIsBounded:
    """継続クラスが続いても連結は暴走しない（45分の授業でカードが消えない）。"""

    def test_segment_count_is_capped(self):
        asm = make(max_segments=3)
        assert asm.add_segment(part("教科書の", t_start=0.0, t_end=0.5)) is None
        assert asm.add_segment(part("四十二ページの", t_start=0.6, t_end=1.1)) is None
        turn = asm.add_segment(part("下のほうの", t_start=1.2, t_end=1.7))
        assert turn is not None
        assert turn.reason == "max_turn" and turn.parts == 3

    def test_audio_span_is_capped(self):
        asm = make(max_turn_s=2.0)
        assert asm.add_segment(part("教科書の", t_start=0.0, t_end=0.5)) is None
        turn = asm.add_segment(part("図を見て", t_start=2.0, t_end=2.5))
        assert turn is not None and turn.reason == "max_turn"


class TestReset:
    def test_reset_drops_the_pending_turn(self):
        asm = make()
        asm.add_segment(part("この部分がですね"))
        asm.reset()
        assert not asm.has_pending and asm.flush() is None


def test_unknown_strategy_is_rejected():
    with pytest.raises(ValueError, match="turn 戦略"):
        make("namo")


class TestTurnIdForPartials:
    """turn_id は `seq` と違い**確定前から**存在する（#29）。partial の宛先になる。"""

    def test_turn_ids_are_monotonic_across_turns(self):
        asm = make("morph")
        first = asm.add_segment(part("原子の数が同じです。"))
        second = asm.add_segment(part("次に進みます。"))
        assert first is not None and second is not None
        assert first.turn_id == 1
        assert second.turn_id == 2

    def test_all_segments_of_a_merged_turn_share_one_id(self):
        asm = make("morph")
        assert asm.add_segment(part("この化学反応式の左側と右側で")) is None
        reserved = asm.current_turn_id
        turn = asm.add_segment(part("原子の数が同じです。"))
        assert turn is not None and turn.turn_id == reserved

    def test_id_is_reserved_before_any_segment_arrives(self):
        """interim が先に来る場合。ASR を呼ぶ前に identity を固定する必要がある。"""
        asm = make("morph")
        reserved = asm.reserve_turn_id()
        assert asm.current_turn_id == reserved
        turn = asm.add_segment(part("原子の数が同じです。"))
        assert turn is not None and turn.turn_id == reserved

    def test_current_turn_id_clears_when_the_turn_closes(self):
        """stale 検出の土台。確定後に返ってきた partial は捨てられなければならない。"""
        asm = make("morph")
        asm.reserve_turn_id()
        assert asm.add_segment(part("原子の数が同じです。")) is not None
        assert asm.current_turn_id is None

    def test_preview_returns_the_whole_pending_turn_not_just_the_interim(self):
        """先生には Turn の全文が見える。interim だけ出すと確定時に文が前へ伸びる。"""
        asm = make("morph")
        assert asm.add_segment(part("この化学反応式の左側と右側で")) is None
        turn_id, revision, text = asm.preview("原子の数が")
        assert text == "この化学反応式の左側と右側で原子の数が"
        assert (turn_id, revision) == (1, 1)

    def test_revision_increases_within_a_turn_and_resets_for_the_next(self):
        asm = make("morph")
        assert asm.preview("この")[1] == 1
        assert asm.preview("この化学")[1] == 2
        assert asm.add_segment(part("原子の数が同じです。")) is not None
        assert asm.preview("次に")[:2] == (2, 1)  # 新しい turn / revision は 1 から

    def test_boundary_with_nothing_pending_releases_a_reserved_id(self):
        """partial だけ出て Segment が来なかった場合（幻覚破棄など）。

        解放しないと turn_id が居座り、次の発話の partial が古い Turn の続きとして
        先生UIに追記されてしまう。
        """
        asm = make("morph")
        asm.reserve_turn_id()
        assert asm.on_boundary() is None
        assert asm.current_turn_id is None

    def test_simple_strategy_also_carries_turn_ids(self):
        asm = make("simple")
        turn = asm.add_segment(part("はい"))
        assert turn is not None and turn.turn_id == 1


class TestTaigenIsNotSplit:
    """体言止めで文中を割らない（#34 の不変条件）。

    ベンチ音源 `taigen-01` の実際の書き起こしを流す。VAD は 700/800ms の間で
    Segment を3つに割るので、**文中で割らないかどうかは分類器だけが決めている**。
    ここが赤い = 名詞止めが確定側へ動いた = 「じゃあ次」で字幕が1枚出てしまう。

    体言止めを確定側へ寄せると `taigen-01` で2件割れる、というのが #34 で
    案C を採らなかった理由（プロトタイプ実測）。この関係を機械判定にしておく。
    """

    def test_noun_final_fragments_merge_into_one_turn(self):
        asm = make("morph")
        # ReazonSpeech の実出力（句読点なし）
        assert asm.add_segment(part("じゃあ次", t_start=0.0, t_end=0.67)) is None
        assert asm.add_segment(part("教科書", t_start=1.22, t_end=2.05)) is None
        turn = asm.add_segment(part("四重にページを開いて下さい", t_start=2.69, t_end=4.80))
        assert turn is not None
        assert turn.parts == 3
        assert turn.reason == "predicate_end"
        assert turn.text == "じゃあ次教科書四重にページを開いて下さい"

    def test_completed_noun_final_waits_for_the_timeout(self):
        """完結した体言止め（`taigen-02`）は文法では確定できず、無音の経過を待つ。

        これは取りこぼしだが、上のテストと**同じ文字列の形**なので表層では選べない。
        待ちの代償は docs/bench/2026-08-24-surface-classifier.md に数字で出してある。
        """
        asm = make("morph")
        assert asm.add_segment(part("じゃあ次教科書")) is None
        turn = asm.on_boundary()
        assert turn is not None
        assert turn.reason == "boundary"


class TestPlainFormConfirmsImmediately:
    """常体の言い切りは即確定する（#34）。

    #34 以前はここが継続扱いで、次の発話と連結して1枚の字幕になっていた
    （ベンチ実測: `joutai-01..03` が 1枚 → 2枚）。
    """

    @pytest.mark.parametrize(
        ("text", "expected_reason"),
        [
            ("これが光合成だ", "predicate_end"),
            ("ここが大事だな", "predicate_end"),
            ("よしはじめるぞ", "predicate_end"),
            ("分かったか", "predicate_end"),
            ("準備ができた班から前に出てきて下さい", "predicate_end"),
        ],
    )
    def test_plain_form_ends_the_turn(self, text, expected_reason):
        asm = make("morph")
        turn = asm.add_segment(part(text))
        assert turn is not None
        assert turn.reason == expected_reason
        assert not asm.has_pending


class TestForcedSplitConfirmsImmediately:
    """max_utterance_s による強制分割（forced=True）は継続クラス末尾でも即確定する（#265）。"""

    def test_forced_continuation_segment_flushes_immediately(self):
        asm = make("morph")
        turn = asm.add_segment(part("温度が高いので、", t_start=0.0, t_end=15.0, forced=True))
        assert turn is not None
        assert turn.reason == "forced_split"
        assert turn.text == "温度が高いので、"
        assert not asm.has_pending

    def test_forced_segment_flushes_along_with_prior_pending_clause(self):
        asm = make("morph")
        assert asm.add_segment(part("まず実験をして、", t_start=0.0, t_end=2.0)) is None
        turn = asm.add_segment(part("温度が上がるので", t_start=2.5, t_end=18.0, forced=True))
        assert turn is not None
        assert turn.reason == "forced_split"
        assert turn.parts == 2
        assert turn.text == "まず実験をして、温度が上がるので"
        assert not asm.has_pending

    def test_forced_sentence_end_keeps_grammatical_reason(self):
        asm = make("morph")
        turn = asm.add_segment(part("実験が終わりました。", t_start=0.0, t_end=16.0, forced=True))
        assert turn is not None
        assert turn.reason == "strong_end"
        assert not asm.has_pending


class TestAlphanumericJoinSpacing:
    @pytest.mark.parametrize(
        ("pieces", "expected"),
        [
            (["HTTP", "200"], "HTTP 200"),
            (["good", "morning"], "good morning"),
            (["pH", "7.0", "です。"], "pH 7.0です。"),
            (["good ", "morning"], "good morning"),
            (["good", " morning"], "good morning"),
            (["この化学反応式の左側と右側で", "原子の数が同じです。"], "この化学反応式の左側と右側で原子の数が同じです。"),
            (["", "ABC", "", "123"], "ABC 123"),
        ],
    )
    def test_join_turn_texts_inserts_space_only_at_ascii_alnum_boundaries(self, pieces, expected):
        assert join_turn_texts(pieces) == expected

    def test_assembler_merge_and_preview_preserve_ascii_word_boundary(self):
        asm = make("morph")
        assert asm.add_segment(part("good", t_start=0.0, t_end=0.5)) is None
        _, _, preview_text = asm.preview("morning")
        assert preview_text == "good morning"
        turn = asm.add_segment(part("morning!", t_start=0.7, t_end=1.2))
        assert turn is not None
        assert turn.text == "good morning!"


class TestEarlyTurnFinalization:
    def test_single_long_segment_splits_at_sentence_end_and_retains_remainder(self):
        asm = make("morph", early_turn_s=12.0)
        first = asm.add_segment(
            part("光合成は葉緑体で行われます。次の図を見て", t_start=0.0, t_end=13.0, asr_ms=300)
        )
        assert first is not None
        assert first.reason == "early_sentence"
        assert first.text == "光合成は葉緑体で行われます。"
        assert first.turn_id == 1
        assert asm.has_pending
        assert asm.current_turn_id == 2

        second = asm.add_segment(part("確認しましょう。", t_start=13.4, t_end=15.0, asr_ms=100))
        assert second is not None
        assert second.turn_id == 2
        assert second.text == "次の図を見て確認しましょう。"
        assert second.asr_ms == 100
        assert first.audio_s + second.audio_s == pytest.approx(14.6)
        assert not asm.has_pending

    def test_multi_segment_long_turn_splits_at_last_valid_sentence_boundary(self):
        asm = make("morph", early_turn_s=12.0)
        assert asm.add_segment(part("「光合成です。」そして", t_start=0.0, t_end=5.0)) is None
        assert asm.add_segment(part("葉緑体の中で", t_start=5.5, t_end=9.0)) is None
        first = asm.add_segment(part("デンプンができます。次の", t_start=9.5, t_end=12.5))
        assert first is not None
        assert first.reason == "early_sentence"
        assert first.text == "「光合成です。」そして葉緑体の中でデンプンができます。"
        assert asm.has_pending

        rem = asm.flush()
        assert rem is not None
        assert rem.text == "次の"
        assert rem.turn_id == first.turn_id + 1

    def test_early_split_ignores_continuation_punctuation_and_decimals(self):
        asm = make("morph", early_turn_s=12.0)
        assert asm.add_segment(part("この部分がですね。水はpH 7.0なので", t_start=0.0, t_end=13.0)) is None
        assert asm.has_pending

    def test_early_split_does_not_fire_before_threshold(self):
        asm = make("morph", early_turn_s=12.0)
        assert asm.add_segment(part("光合成は大切です。次の図を見て", t_start=0.0, t_end=10.0)) is None
        assert asm.has_pending
