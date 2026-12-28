"""翻訳前の軽量フィラー除去（#270）のユニットテスト。"""

from __future__ import annotations

import asyncio
import json
from itertools import permutations
from pathlib import Path

import numpy as np
import pytest

from server.asr.base import ASRResult
from server.asr.fake_engine import FakeASREngine
from server.config import AppConfig, MtConfig, VadConfig
from server.mt.fake_engine import FakeTranslationEngine
from server.mt.filler import strip_fillers_for_mt
from server.pipeline import Pipeline
from server.recorder import SessionRecorder
from server.roster import Roster
from tests.helpers import RecordingSocket, silence_pcm, speech_pcm


class FixedTextASR(FakeASREngine):
    def __init__(self, text: str) -> None:
        super().__init__()
        self._text = text

    def transcribe(self, pcm16: np.ndarray, sample_rate: int) -> ASRResult:
        return ASRResult(text=self._text)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("えーと、光合成は大事です。", "光合成は大事です。"),
        ("えーと、北極と南極を比べてください。", "北極と南極を比べてください。"),
        ("木星は、えっと、地球と火星を並べると分かります。", "木星は、地球と火星を並べると分かります。"),
        ("えっと、次は実験です。", "次は実験です。"),
        ("ええと、教科書を開いてください。", "教科書を開いてください。"),
        ("えーっと、ここが重要です。", "ここが重要です。"),
        ("えー、今日は地理です。", "今日は地理です。"),
        ("あのー、水半球と言います。", "水半球と言います。"),
        ("あのう、少し待ってください。", "少し待ってください。"),
        ("あの、質問はありますか。", "質問はありますか。"),
        ("あの、地図を見てください。", "地図を見てください。"),
        ("そのー、地球の半分です。", "地球の半分です。"),
        ("まあ、それで構いません。", "それで構いません。"),
        ("まあ、そうです。", "そうです。"),
        ("えー、まあ、次はこれです。", "次はこれです。"),
        ("ここは、えっと、これです。", "ここは、これです。"),
        ("北極、ええと、南極の順です。", "北極、南極の順です。"),
        ("北極、ええと、南極、の順です。", "北極、南極、の順です。"),
        ("えー、まあ、では次に進みます。", "では次に進みます。"),
        ("えー、まあ、はじめます。", "はじめます。"),
        ("光合成は、えっと、光が必要です。", "光合成は、光が必要です。"),
        ("先生は、えっと、明日も教室にいます。", "先生は、明日も教室にいます。"),
        ("えっと、第二問の正解はおやです。", "第二問の正解はおやです。"),
        ("第一問の正解は、えっと、第二次世界大戦です。", "第一問の正解は、第二次世界大戦です。"),
        ("一番は、えー、一番大きいものです。", "一番は、一番大きいものです。"),
        ("えーと、赤・青・黄を選ぶ。", "赤・青・黄を選ぶ。"),
        ("うーん、なぜ？", "なぜ？"),
        ("えーと、まあ、これを見てください。", "これを見てください。"),
        ("えーと、今日は、えっと、『あら、まあ、おや』を読みます。", "今日は、『あら、まあ、おや』を読みます。"),
        ("うーん、難しいですね。", "難しいですね。"),
        ("んー、どうでしょう。", "どうでしょう。"),
        ("えーと、あのー、光合成について学びます。", "光合成について学びます。"),
        ("えーと 光合成について学びます。", "光合成について学びます。"),
        ("光合成は、えーと、植物の働きです。", "光合成は、植物の働きです。"),
        ("光合成は、えーと、あのー、植物の働きです。", "光合成は、植物の働きです。"),
        ("ここまでです。えーと、次は実験です。", "ここまでです。次は実験です。"),
        ("光合成は大事です、えーと。", "光合成は大事です。"),
        ("光合成は大事です、えーと", "光合成は大事です"),
        ("あの、あの人の意見です。", "あの人の意見です。"),
    ],
)
def test_strips_standalone_fillers(raw: str, expected: str) -> None:
    assert strip_fillers_for_mt(raw) == expected


@pytest.mark.parametrize(
    "text",
    [
        "あの人は先生です。",
        "その通りだと思います。",
        "まあまあよくできました。",
        "まあ、おや。",
        "うーん、あら、おや。",
        "あら、おや、うーん。",
        "えー、びー、しー、でぃー。",
        "「あら」、まあ、「おや」。",
        "感動詞は、ああ・まあ・うーん・えーと・はいの五つです。",
        "感動詞は、ああ、まあ、うーん、えーと、はいの五つです。",
        "あら、まあ、おやを読みます。",
        "次の例です。あら、まあ、おや。次も同じです。",
        "あの時代には鉄道がありませんでした。",
        "この、その、あの、どの。",
        "この・その・あの・どの",
        "あの、その、この。",
        "あの、あれ、あそこ、あちら。",
        "あの・あそこ・あちら",
        "あの、こちら、そちら、あちら。",
        "あの、そう、こう、どう。",
        "あの、ああ、あんな、あちら。",
        "あの、こういう、そういう、ああいう、どういう。",
        "あの、あいつ、あれ。",
        "あの、これら、それら、あれら。",
        "あの、どれ？",
        "あの、あれの二語を書いてください。",
        "あの・あちらを使います。",
        "あの、どれが問題ですか。",
        "あの、「あれ」、「あそこ」を読みます。",
        "あの、あれです。",
        "あの、こちらでした。",
        "あの、ある、いわゆる。",
        "あの、大きな。",
        "あの、大きなと小さなです。",
        "話し手からも聞き手からも遠いときは、あの。",
        "はい、そうです。",
        "水は液体です。",
    ],
)
def test_preserves_content_words(text: str) -> None:
    assert strip_fillers_for_mt(text) == text


@pytest.mark.parametrize("word", ["えー", "まあ", "えーと", "うーん", "あのー"])
@pytest.mark.parametrize("separator", ["、", "，", ",", "、 ", "・"])
def test_reading_a_word_in_any_position_preserves_it(word: str, separator: str) -> None:
    for position in range(3):
        items = ["あら", "おや"]
        items.insert(position, word)
        words = separator.join(items)
        for prefix in ("", "例は、", "次の例です。"):
            for suffix in ("。", "は感動詞です。", "が答えです。", "の三語です。", "を読みます。"):
                spoken = prefix + words + suffix
                assert strip_fillers_for_mt(spoken) == spoken
        quoted = f"『{words}』を読みます。"
        assert strip_fillers_for_mt("えっと、" + quoted) == quoted


@pytest.mark.parametrize("others", [("びー", "しー"), ("Ｂ", "２"), ("あら", "おや"), ("赤", "青")])
@pytest.mark.parametrize("separator", ["、", "，", ", ", "　"])
def test_answer_list_allows_a_pause_before_its_particle(others: tuple[str, str], separator: str) -> None:
    for position in range(3):
        answers = list(others)
        answers.insert(position, "えー")
        for tail in ("の順です。", "が正解です。", "を読みます。", "と答えます。"):
            spoken = "答えは、" + separator.join(answers) + separator + tail
            assert strip_fillers_for_mt(spoken) == spoken
            assert strip_fillers_for_mt("えっと、" + spoken + "まあ、続けます。") == spoken + "続けます。"


@pytest.mark.parametrize("separator", ["、", "，", ",", " ", "　", "・"])
def test_embedded_list_keeps_two_words_and_consecutive_hesitation_words(separator: str) -> None:
    for words in (("まあ", "おや"), ("あら", "まあ"), ("うーん", "えーと"), ("えっと", "まあ", "おや")):
        spoken = "例を読みます。" + separator.join(words) + "を比べましょう。"
        assert strip_fillers_for_mt(spoken) == spoken


@pytest.mark.parametrize("second, third", [("びー", "しー"), ("ビー", "シー"), ("Ｂ", "C"), ("b", "ｃ")])
def test_reading_letters_with_mixed_separators(second: str, third: str) -> None:
    for left, right in (("　", "、"), ("，", " "), ("、", "・")):
        spoken = f"例は、えー{left}{second}{right}{third}の三文字です。"
        assert strip_fillers_for_mt(spoken) == spoken


@pytest.mark.parametrize("separator", ["、", "，", ",", "　", "・"])
def test_reading_choices_preserves_numbers_and_long_words_without_protecting_other_sentences(separator: str) -> None:
    for words, ending in (
        (("えー", "２", "Ｂ"), "の三文字です。"),
        (("えー", "２", "Ｂ"), "の三択から選んでください。"),
        (("うーん", "分からない"), "の二つから選びます。"),
        (("えっと", "思い出す", "答える"), "の３語を読みます。"),
        (("まあ", "難しい"), "を読みます。"),
        (("うーん", "お手上げ"), "の二択です。"),
        (("えー", "Ｂ", "Ｃ"), "から選びます。"),
        (("まあ", "さようなら"), "の二語です。"),
        (("うーん", "電車"), "を比べましょう。"),
        (("えっと", "「こんにちは」"), "を読みます。"),
        (("まあ", "ありがとうございました"), "から選んでください。"),
    ):
        spoken = separator.join(words) + ending
        assert strip_fillers_for_mt(spoken) == spoken
        assert strip_fillers_for_mt("えっと、次の例です。" + spoken) == "次の例です。" + spoken


@pytest.mark.parametrize("spoken", [
    "返事は、うーん、そうですか、なるほどの三つを読みます。",
    "選択肢は、うーん、賛成です、反対ですの三択です。",
    "選択肢は、えー、びー、それとも、しーの三択です。",
    "えー、２、３の中から選びます。",
    "同じです、うーん、違いますの三つです。",
    "賛成です、反対です、うーんの三択です。",
    "まあ、表を見ましたか、分かりませんの３つです。",
    "うーん、「はい、そうです」、分からないの三つです。",
    "返事は、 うーん、 問題ないです、 「はい、そうです。」の三つを読みます。",
    "あの、質問がありますかの二つです。",
    "返事は、うーん、賛成です、反対ですの中から選んでください。",
    "えー、２、３", "２、えー、３", "２、３、えー",
    "えー、びー、しー、この三文字を順番に書きましょう。",
    "国語の例です。まあ、あら、おや、これらの三語は感動詞です。",
    "例は、まあ、あら、おや、これらの三語です。",
    "うーん、賛成です、反対です、それらの３つから選びます。",
    "まあ、あら、おや、あちらの三語です。",
    "えー、びー、しーの二文字目を答えてください。",
    "まあ、あら、おやの二語目を答えなさい。",
    "えー、Ｂ、Ｃ、Ｄの三文字目は何ですか。",
    "うーん、賛成です、反対ですの２つめを読みます。",
    "うーん、賛成です、反対ですの二番目を選びます。",
    "うーん、賛成です、反対ですの第２語です。",
    "感動詞は、まあ、あら、おやから一つ選びます。",
    "うーん、賛成です、反対ですから１つを選んでください。",
    "えー、２、Ｂの中から２個選びます。",
    "次の三文字、えー、びー、しーの二文字ずつの組み合わせは何通りですか。",
    "えー、びー、しーの二文字ずつの組み合わせは何通りですか。",
    "次の三文字、えー、びー、しーの最初の二文字を答えてください。",
    "感動詞の例、まあ、おや、あらの最初の二語を訳してください。",
    "えー、びー、しーの最初の二文字を読みます。",
    "三種類の感動詞、まあ、おや、あらの二語ずつを使って文を作ってください。",
    "えー、びー、しーの二文字で組み合わせを作ります。",
    "まあ、あら、おやの二語を一組にしてください。",
    "次の三語、まあ、あら、おやの二語を読みます。",
    "うーん、賛成です、反対ですの一つを答えましょう。",
    "えー、びー、しーの二文字を選んで、残りの一文字を答えなさい。",
    "まあ、あら、おやの二語を選んで、残りの一語で文を作ります。",
    "えー、Ｂ、Ｃの２つに丸を付けてください。",
    "まあ、あら、おやの二語を比べてください。",
    "うーん、賛成です、反対ですの二つを選んでください。",
    "えー、びー、しーの二文字を読んで、残りを書きます。",
    "えー、びー、しーから異なる二文字を選ぶと組み合わせは三通りです。",
    "えー、Ｂ、Ｃから異なる２文字を選んでください。",
    "えー、２、３から順序を考えずに取り出します。",
    "２，えー，３の中から好きなものを選びましょう。",
    "あら、おや、まあから最初の一語を使います。",
    "うーん、賛成です、反対ですから一番近いものに丸を付けます。",
    "まあ、「あら、おや」、さようならから一語ずつ書き写します。",
    "まあ、あれの二語は感動詞です。",
    "うーん、あれの二語を書いてください。",
    "えー、それの２語を使います。",
    "選択肢の一つ目は、うーん、二つ目は、はい。",
    "一つ目は、はい。二つ目は、まあ。",
    "第１番は、えー、第２番は、びー。",
    "候補の１番目は、はい、２番目は、うーん、３番目は、いいえ。",
    "感動詞を三つ読みます。まあ。あら。おや。",
    "次の３語を読みます。あら。うーん。おや。",
    "返事を三つ読みます。賛成です。反対です。うーん。",
    "感動詞は、まあ。あら。おや。",
    "まあ。あら。おや。これらの三語を読みます。",
    "うーん。あら。おやの三語です。",
])
def test_reading_complete_items_keeps_the_whole_enumeration(spoken: str) -> None:
    assert strip_fillers_for_mt(spoken) == spoken
    assert strip_fillers_for_mt("えっと、次の例です。" + spoken) == "次の例です。" + spoken


@pytest.mark.parametrize("heading", [
    "三つの選択肢は、", "次の３つの返事、", "選択肢は次の三つです。", "選択肢を３つ読みます。",
    "次の三つから選んでください。", "選択肢は、", "選択肢：", "例は、",
])
@pytest.mark.parametrize("items", [
    "うーん、賛成です、反対です。", "賛成です，まあ，反対です。", "賛成です, 反対です, うーん。",
    "まあ　「はい、賛成です。」　『いいえ、反対です。』。", "うーん、これがいいです、この案にします。",
])
def test_list_introduction_preserves_complete_sentences(heading: str, items: str) -> None:
    spoken = heading + items
    assert strip_fillers_for_mt(spoken) == spoken
    assert strip_fillers_for_mt("えっと、" + spoken) == spoken
    quoted = "『" + spoken + "』を訳してください。"
    assert strip_fillers_for_mt(quoted) == quoted
    lesson = "えっと、次の問題です。" + spoken + "えー、次に進みます。"
    assert strip_fillers_for_mt(lesson) == "次の問題です。" + spoken + "次に進みます。"


@pytest.mark.parametrize("label", [
    "問{}", "第{}問", "{}問目", "問題{}", "第{}問の答え", "{}番の答え",
    "第{}問の正解", "{}番の正解", "問題{}の回答例", "第{}問の空欄に入る言葉",
])
@pytest.mark.parametrize("digits", ["一二三", "１２３", "123"])
def test_answer_after_question_number_is_content(label: str, digits: str) -> None:
    first, second, third = (label.format(digit) for digit in digits)
    for sep in ("。", "、"):
        for reply in ("うーん", "まあ"):
            text = f"{first}、{reply}{sep}{second}は、はい{sep}{third}、{reply}。"
            assert strip_fillers_for_mt(text) == text
        hesitation = f"{first}は、えっと、次のページです。"
        assert strip_fillers_for_mt(hesitation) == f"{first}は、次のページです。"


@pytest.mark.parametrize("topic", [
    "空欄に入る言葉は", "正しい読みが", "次の人の返事も", "最初の空欄の答えは",
    "Ａに入る語は", "①に入る語は", "（１）に入る語は",
])
@pytest.mark.parametrize("reply", ["うーん", "まあ", "えー"])
def test_only_reply_after_a_topic_is_content(topic: str, reply: str) -> None:
    for separator, ending in (("、", "。"), ("，", "．"), ("　", ""), ("…", "。")):
        spoken = topic + separator + reply + ending
        assert strip_fillers_for_mt(spoken) == spoken
    assert strip_fillers_for_mt(f"{topic}、{reply}、まだ分かりません。") == f"{topic}、まだ分かりません。"


@pytest.mark.parametrize(("first", "second"), [
    ("最初の空欄の答えは", "次の空欄の答えは"), ("前者は", "後者は"),
    ("空欄１が", "空欄２が"), ("①は", "②も"), ("甲も", "乙も"),
])
@pytest.mark.parametrize("other", ["まあ", "はい", "反対です"])
def test_parallel_topics_keep_their_own_answers(first: str, second: str, other: str) -> None:
    for sep in ("、", "，", ", ", "　", "…"):
        spoken = sep.join((first, "うーん", second, other)) + "。"
        assert strip_fillers_for_mt(spoken) == spoken
    assert strip_fillers_for_mt(f"{first}、うーん、後で確認します。") == f"{first}、後で確認します。"


@pytest.mark.parametrize(("first", "second"), [
    ("第一問の正解は", "第二問の正解は"), ("問１", "問２は"), ("１番の記号", "２番の記号は"),
    ("一問目の答えが", "二問目の答えが"), ("最初の空欄は", "次の空欄は"),
    ("前者は", "後者は"), ("①は", "②も"), ("一の解答", "二の解答は"),
])
@pytest.mark.parametrize("reply", ["まあ", "うーん"])
def test_next_answer_need_not_pause_after_its_label(first: str, second: str, reply: str) -> None:
    for pause in ("", "、"):
        spoken = f"{first}、{reply}、{second}{pause}おやです。"
        assert strip_fillers_for_mt(spoken) == spoken
        assert strip_fillers_for_mt("えっと、" + spoken) == spoken
    assert strip_fillers_for_mt(f"{first}、{reply}、まだ分かりません。") == f"{first}、まだ分かりません。"


@pytest.mark.parametrize("label", ["答え", "正解", "解答", "回答"])
def test_answer_label_can_omit_the_particle(label: str) -> None:
    for first, second in permutations(("うーん", "まあ")):
        for sep in ("。", "、"):
            spoken = f"一の{label}、{first}{sep}二の{label}、{second}。"
            assert strip_fillers_for_mt(spoken) == spoken
    assert strip_fillers_for_mt(f"一の{label}、えっと、黒板に書きます。") == f"一の{label}、黒板に書きます。"


@pytest.mark.parametrize("ending", ["を入れます。", "と書きます。", "です。", "でした。", "でしょうか。", "である。"])
@pytest.mark.parametrize("pause", ["、", "，", "　"])
def test_answer_before_a_detached_particle_or_copula(ending: str, pause: str) -> None:
    for answer in ("まあ", "うーん"):
        spoken = f"空欄には{pause}{answer}{pause}{ending}"
        assert strip_fillers_for_mt(spoken) == spoken
        assert strip_fillers_for_mt("えっと、" + spoken + "まあ、次に進みます。") == spoken + "次に進みます。"


@pytest.mark.parametrize("words", ["えー、びー、しー", "えー、Ｂ、Ｃ", "賛成です、うーん、反対です"])
@pytest.mark.parametrize("link", ["の", "、の", "、", "，", "　"])
def test_total_after_a_pause_counts_the_preceding_items(words: str, link: str) -> None:
    for ending in ("三つの中から選んでください。", "３つです。"):
        spoken = words + link + ending
        assert strip_fillers_for_mt(spoken) == spoken


@pytest.mark.parametrize("label", ["空欄{}", "設問{}", "例文の{}", "Ａ-{}", "記号（{}）", "{}"])
@pytest.mark.parametrize("digits", ["123", "１２３", "一二三", "①②③"])
def test_answers_after_numbered_labels_are_content(label: str, digits: str) -> None:
    for sep in ("、", "。"):
        for answers in (("まあ", "うーん", "まあ"), ("うーん", "まあ", "うーん"), ("まあ", "はい", "いいえ")):
            spoken = sep.join(f"{label.format(n)}、{a}" for n, a in zip(digits, answers)) + "。"
            assert strip_fillers_for_mt(spoken) == spoken
    heading = label.format(digits[0])
    assert strip_fillers_for_mt(f"{heading}、えっと、次のページです。") == f"{heading}、次のページです。"


@pytest.mark.parametrize("label", ["空欄", "設問"])
@pytest.mark.parametrize("marks", ["アイ", "AB", "ＡＢ"])
@pytest.mark.parametrize("sep", ["、", "。"])
def test_answers_after_lettered_labels_are_content(label: str, marks: str, sep: str) -> None:
    for first, second in (("うーん", "まあ"), ("まあ", "うーん"), ("うーん", "はい")):
        spoken = f"{label}{marks[0]}、{first}{sep}{label}{marks[1]}、{second}。"
        assert strip_fillers_for_mt(spoken) == spoken
    heading = label + marks[0]
    assert strip_fillers_for_mt(f"{heading}、えっと、次のページです。") == f"{heading}、次のページです。"


@pytest.mark.parametrize("noun", ["ドア", "CD", "ＣＤ"])
def test_word_ending_in_a_letter_does_not_label_an_answer(noun: str) -> None:
    assert strip_fillers_for_mt(f"{noun}、えっと、{noun}、確認します。") == f"{noun}、{noun}、確認します。"


@pytest.mark.parametrize("reply", ["うーん", "まあ"])
def test_parallel_answers_with_an_instruction_in_another_sentence(reply: str) -> None:
    answers = f"賛成です、{reply}、反対です。"
    for spoken in (answers, "次の三つを順に読みましょう。" + answers, answers + "以上の三つを順に読みましょう。"):
        assert strip_fillers_for_mt(spoken) == spoken
    for order in permutations(("賛成です", reply, "反対です")):
        spoken = "、".join(order) + "。以上の三つを順に読みましょう。"
        assert strip_fillers_for_mt(spoken) == spoken


@pytest.mark.parametrize("spoken", [
    "最初の空欄には、まあ、を入れ、次の空欄には、うーん、を入れます。",
    "第一問の正解は、まあ、です。第二問の正解は、うーん、です。",
    "前者は、うーん、中間は、まあ、後者は、はい。",
    "空欄に入る言葉は、うーん。次の空欄は、まあ。",
    "答えを言います。まあ。",
    "答えを言います。うーん。",
    "声に出して読みます。えー。続けます。",
    "一番の正解は、えー。二番の正解は、びー。三番の正解は、えー。",
    "第一問に入る語は、うーん。第二問に入る語は、まあ。",
    "第一問、正解は、うーん。第二問、答えは、まあ。",
    "問１　解答は、えー。問２　解答は、びー。",
    "問１の記号は、えー、問２の記号は、びー。",
    "問題１の読み方：まあ。問題２の読み方：うーん。",
    "次の選択肢は、賛成です、うーん。どちらかを選んでください。",
    "選択肢は、まあ、賛成です。どちらが正しいでしょうか。",
    "選択肢は、まあ、うーん。",
    "候補は、反対です、まあ。",
])
def test_a_reply_can_fill_an_answer_slot_or_one_of_two_choices(spoken: str) -> None:
    assert strip_fillers_for_mt(spoken) == spoken
    lesson = "えっと、始めます。" + spoken + "えー、次に進みます。"
    assert strip_fillers_for_mt(lesson) == "始めます。" + spoken + "次に進みます。"


@pytest.mark.parametrize("heading", [
    "この問題の選択肢は二つです。", "国語の返事を二つ読みます。", "ここで次の二つから選びます。",
    "この設問の候補は次の２つです。", "問題の二つの選択肢は、",
])
def test_prefixed_pair_keeps_both_choices(heading: str) -> None:
    for choices in ("賛成です、うーん。", "まあ、賛成です。", "まあ、うーん。"):
        assert strip_fillers_for_mt(heading + choices) == heading + choices


@pytest.mark.parametrize("reply", ["うーん", "まあ"])
@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_announced_count_preserves_every_order_of_responses(reply: str, order: tuple[int, ...]) -> None:
    answers = ("賛成です", reply, "反対です")
    for heading in (
        "次の三つから選びなさい、", "次の三つから選んでください、",
        "返事を３つ読み上げます。", "次の3つを一度ずつ復唱してください：",
        "次の三つを、声に出して読みましょう、", "選択肢を三つ、順番に紹介します。",
    ):
        spoken = heading + "、".join(answers[i] for i in order) + "。"
        assert strip_fillers_for_mt(spoken) == spoken
        assert strip_fillers_for_mt("えっと、次の問題です。" + spoken + "えー、次です。") == (
            "次の問題です。" + spoken + "次です。"
        )


@pytest.mark.parametrize("spoken, expected", [
    ("答えは、まあ、とても簡単です。", "答えは、とても簡単です。"),
    ("賛成です、えっと、理由を説明します。", "賛成です、理由を説明します。"),
    ("今日は晴れです、まあ、明日は雨です。", "今日は晴れです、明日は雨です。"),
    ("以上です。うーん、次に進みます。", "以上です。次に進みます。"),
    ("答えは、うーん、では次に確認します。", "答えは、では次に確認します。"),
    ("えっと、ですから繰り返します。", "ですから繰り返します。"),
    ("候補は、えっと、二つです。", "候補は、二つです。"),
    ("えっと、Ａ、Ｂ、２つです。", "Ａ、Ｂ、２つです。"),
    ("えっと、Ａ、Ｂ、２つの中から選びます。", "Ａ、Ｂ、２つの中から選びます。"),
    ("三つの選択肢は、えっと、次のページにあります。", "三つの選択肢は、次のページにあります。"),
    ("選択肢は、うーん、少し待ってください。", "選択肢は、少し待ってください。"),
    ("選択肢は、えっと、１、２、３の三択です。", "選択肢は、１、２、３の三択です。"),
    ("二つの選択肢は、えっと、賛成です、反対です。", "二つの選択肢は、賛成です、反対です。"),
    ("次の三つから選びます。えー、まず説明します。", "次の三つから選びます。まず説明します。"),
    ("先生は、えっと、明日から実験を始めます。", "先生は、明日から実験を始めます。"),
    ("まず、えー、ここから始めます。", "まず、ここから始めます。"),
    ("えー、まあ、今から二文字を選びます。", "今から二文字を選びます。"),
    ("えー、分からない人は後で聞いてください。", "分からない人は後で聞いてください。"),
    ("一つ目は、えっと、次のページです。", "一つ目は、次のページです。"),
    ("二つ目は、うーん、少し待ってください。", "二つ目は、少し待ってください。"),
    ("第一問の正解は、うーん、分かりません。", "第一問の正解は、分かりません。"),
    ("問１の記号は、えー、黒板を見てください。", "問１の記号は、黒板を見てください。"),
    ("候補は、えっと、次のページにあります。", "候補は、次のページにあります。"),
    (
        "選択肢は、うーん、少し待ってください。選択肢を読みます。",
        "選択肢は、少し待ってください。選択肢を読みます。",
    ),
    ("感動詞を三つ読みます。えっと、まず説明します。", "感動詞を三つ読みます。まず説明します。"),
    ("三つ読み上げます。えー、まず説明します。", "三つ読み上げます。まず説明します。"),
    ("窓を二つ開けます。えっと、次に進みます。", "窓を二つ開けます。次に進みます。"),
    ("まあ、さようならの二語です。えっと、次に進みます。", "まあ、さようならの二語です。次に進みます。"),
    (
        "えー、びー、しーの二文字を選んで、残りを書きます。えっと、次に進みます。",
        "えー、びー、しーの二文字を選んで、残りを書きます。次に進みます。",
    ),
    ("二つから選びなさい、えっと、賛成です、反対です。", "二つから選びなさい、賛成です、反対です。"),
])
def test_list_introduction_still_allows_an_actual_hesitation(spoken: str, expected: str) -> None:
    assert strip_fillers_for_mt(spoken) == expected


@pytest.mark.parametrize("quoted", [
    "『例は、まあ、あら、おや、これらの三語です。』",
    "「例は、まあ、あら、おやの二語です。」",
    "『A、えー、２、Ｂの二択です。次の語は「まあ」です。』",
    "「例は、えー、「あら、おや」、代表の二択です。」",
    "『例は、まあ、『難しいです。』、おやの二つです。』",
])
def test_count_inside_a_quote_does_not_split_the_quote(quoted: str) -> None:
    spoken = quoted + "を訳してください。"
    assert strip_fillers_for_mt(spoken) == spoken
    assert strip_fillers_for_mt("えっと、" + spoken) == spoken


@pytest.mark.parametrize("sentence", [
    "２ページを開きます。", "一度聞いてください。", "２つ目は同じです。", "電車が来ます。",
    "これは、例の二語です。", "今は二語です。", "この図を読みます。", "地図を開いてください。",
    "三択から選んでください。", "次の二語を読みます。", "二つから選びます。",
    "分からないときは三択から選んでください。", "次の文を読みます。", "２ページを読みます。",
    "１、２、３の三択から選んでください。", "今から選びます。", "Ａ、Ｂの２択です。",
    "はい、いいえの二つを読みます。", "賛成です、反対ですの二択から選びます。",
    "次の三文字を二文字ずつ読みます。", "二語ずつを使って文を作ってください。",
    "２、３ページを開いてください。", "次の三文字を書きなさい。",
    "写真の中から選びます。",
    "この三文字を順番に書きましょう。", "これらの三語を読みます。",
    "次の二文字目を答えてください。", "２つ目の資料を開いてください。",
    "今から一つ選びます。", "三択から一つ選びます。", "写真の中から一つ選びます。",
])
def test_ordinary_instruction_with_a_number_or_a_noun_is_not_a_list(sentence: str) -> None:
    assert strip_fillers_for_mt("えっと、" + sentence) == sentence


@pytest.mark.parametrize("sentence", ["これを見てください。", "この図です。", "地図を開いてください。", "そうです。"])
def test_consecutive_hesitations_before_an_instruction_are_removed(sentence: str) -> None:
    for intro in ("えー　まあ、", "まあ、えーと、", "うーん、 あのー "):
        assert strip_fillers_for_mt(intro + sentence) == sentence


@pytest.mark.parametrize("word", ["アレ", "ソレ", "ドレ", "コレラ", "アソコ", "コチラ", "ドッチ", "アイツ"])
def test_reading_katakana_demonstratives_preserves_both_words(word: str) -> None:
    spoken = f"あの、{word}を一語ずつひらがなで書きなさい。"
    assert strip_fillers_for_mt(spoken) == spoken


@pytest.mark.parametrize("noun", ["アプリ", "ドリル", "ココア", "ソフト", "ノート"])
def test_katakana_nouns_still_allow_a_leading_hesitation(noun: str) -> None:
    instruction = f"{noun}を見てください。"
    assert strip_fillers_for_mt("あの、" + instruction) == instruction


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "えーと",
        "えーと、",
        "えーと、あのー。",
        "うーん。",
    ],
)
def test_filler_only_utterance_keeps_original(text: str) -> None:
    assert strip_fillers_for_mt(text) == text


@pytest.mark.parametrize("filler_removal", [True, False])
def test_pipeline_and_recorder_preserve_original_ja_while_mt_receives_stripped(
    tmp_path: Path, filler_removal: bool
) -> None:
    spoken = "えーと、光合成には日光が必要です。"
    expected_mt_input = "光合成には日光が必要です。" if filler_removal else spoken

    async def scenario() -> None:
        config = AppConfig(
            vad=VadConfig(engine="energy", threshold=300),
            mt=MtConfig(engine="fake", filler_removal=filler_removal),
        )
        roster = Roster()
        teacher = RecordingSocket()
        student = RecordingSocket()
        await roster.add(teacher, "teacher")
        await roster.add(student, "student", "en")

        mt = FakeTranslationEngine(["en"])
        pipeline = Pipeline(roster, config, FixedTextASR(spoken), mt)
        recorder = SessionRecorder(tmp_path, config.language_codes)
        pipeline.on_utterance = recorder.append_utterance
        pipeline.on_translation = recorder.append_translation

        await pipeline.set_accepting_audio(True)
        await pipeline.start()
        try:
            pcm = np.concatenate([speech_pcm(2000, 1.0), silence_pcm(1.2)]).tobytes()
            await pipeline.feed_audio(pcm)
            await pipeline.drain(timeout=5)
            for sender in roster._senders.values():
                await asyncio.wait_for(sender._queue.join(), timeout=5)
        finally:
            await pipeline.stop()
        out_dir = recorder.write(final=True)

        finals = [f for f in teacher.sent if f["type"] == "asr_final"]
        captions = [f for f in student.sent if f["type"] == "caption"]
        assert [f["ja"] for f in finals] == [spoken]
        assert [f["ja"] for f in captions] == [spoken]
        assert [f["text"] for f in captions] == [f"[en] {expected_mt_input}"]
        assert mt.calls == [(expected_mt_input, "en")]

        assert out_dir is not None
        jsonl_rows = [
            json.loads(line)
            for line in (out_dir / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert [row["ja"] for row in jsonl_rows] == [spoken]
        md_text = (out_dir / "transcript.ja.md").read_text(encoding="utf-8")
        assert spoken in md_text

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("short", "full"),
    [
        ("あれ、あそこ、あちら。", "あの、あれ、あそこ、あちら。"),
        ("あれとあそこを書いてください。", "あの、あれとあそこを書いてください。"),
        ("大きな、小さな。", "あの、大きな、小さな。"),
        ("あら、おや。", "あら、まあ、おや。"),
        ("「あら、おや」を読みます。", "「あら、まあ、おや」を読みます。"),
        pytest.param("あら、おやは感動詞です。", "あら、まあ、おやは感動詞です。", id="subject"),
        pytest.param("あら、おやを書きます。", "まあ、あら、おやを書きます。", id="leading"),
        pytest.param("びー、しーの三文字を書きます。", "えー、びー、しーの三文字を書きます。", id="alphabet"),
        pytest.param("Ｂ、Cを読みます。", "えー　Ｂ、Cを読みます。", id="mixed-alphabet"),
        pytest.param("例は、２、Ｂの三文字です。", "例は、えー、２、Ｂの三文字です。", id="digits"),
        pytest.param("空欄に入る言葉は、うーん。", "空欄に入る言葉は、まあ。", id="unnumbered-answers"),
        pytest.param("前者は、うーん、後者は、はい。", "前者は、まあ、後者は、はい。", id="paired-answers"),
        pytest.param(
            "空欄1、まあ、空欄2、うーん、空欄3、まあ。", "空欄1、うーん、空欄2、まあ、空欄3、うーん。",
            id="number-after-label",
        ),
        pytest.param(
            "賛成です、うーん、反対です。以上の三つを順に読みましょう。",
            "賛成です、まあ、反対です。以上の三つを順に読みましょう。", id="following-sentence",
        ),
        pytest.param(
            "最初の空欄には、まあ、を入れ、次の空欄には、うーん、を入れます。",
            "最初の空欄には、うーん、を入れ、次の空欄には、まあ、を入れます。", id="objects",
        ),
        pytest.param(
            "第一問の正解は、まあ、です。第二問の正解は、うーん、です。",
            "第一問の正解は、うーん、です。第二問の正解は、まあ、です。", id="copulas",
        ),
        pytest.param("答えは、えー、びー、しー、の順です。", "答えは、びー、えー、しー、の順です。", id="order-12"),
        pytest.param("答えは、びー、えー、しー、の順です。", "答えは、びー、しー、えー、の順です。", id="order-23"),
        pytest.param(
            "第一問の正解は、うーん、第二問の正解はおやです。",
            "第一問の正解は、まあ、第二問の正解はおやです。", id="next-answer-without-pause",
        ),
        pytest.param(
            "一の答え、まあ。二の答え、うーん。", "一の答え、うーん。二の答え、まあ。", id="answer-labels",
        ),
        pytest.param(
            "第一問の正解は、うーん。第二問の正解は、まあ。",
            "第一問の正解は、まあ。第二問の正解は、うーん。", id="ordered-replies",
        ),
        pytest.param(
            "次の選択肢は、賛成です、うーん。どちらかを選んでください。",
            "次の選択肢は、賛成です、まあ。どちらかを選んでください。", id="two-alternatives",
        ),
        pytest.param(
            "次の三つから選びなさい、賛成です、うーん、反対です。",
            "次の三つから選びなさい、賛成です、まあ、反対です。", id="announced-order",
        ),
        pytest.param(
            "選択肢の一つ目は、うーん、二つ目は、はい。",
            "選択肢の一つ目は、まあ、二つ目は、はい。", id="numbered-answers",
        ),
        pytest.param(
            "感動詞を三つ読みます。まあ。あら。おや。",
            "感動詞を三つ読みます。うーん。あら。おや。", id="one-answer-per-sentence",
        ),
        pytest.param(
            "びー、しーから異なる二文字を選ぶと組み合わせは三通りです。",
            "えー、びー、しーから異なる二文字を選ぶと組み合わせは三通りです。", id="modified-selection",
        ),
        pytest.param(
            "まあ、あら、おやの二語を選んで、残りの一語で文を作ります。",
            "うーん、あら、おやの二語を選んで、残りの一語で文を作ります。", id="choose-subset",
        ),
        pytest.param(
            "三つの選択肢は、うーん、賛成です、反対です。",
            "三つの選択肢は、まあ、賛成です、反対です。", id="intro-count",
        ),
        pytest.param(
            "選択肢は、うーん、賛成です、反対です。", "選択肢は、まあ、賛成です、反対です。", id="intro",
        ),
        pytest.param(
            "三種類の感動詞、まあ、おや、あらの二語ずつを使って文を作ってください。",
            "三種類の感動詞、うーん、おや、あらの二語ずつを使って文を作ってください。", id="group-size",
        ),
        pytest.param(
            "感動詞は、まあ、あら、おやから一つ選びます。",
            "感動詞は、うーん、あら、おやから一つ選びます。", id="selection-size",
        ),
        pytest.param(
            "びー、しーの二文字目を答えてください。",
            "えー、びー、しーの二文字目を答えてください。", id="ordinal",
        ),
        pytest.param(
            "例は、まあ、あら、おや、これらの三語です。",
            "例は、うーん、あら、おや、これらの三語です。", id="reference-after-list",
        ),
        pytest.param(
            "返事は、うーん、そうですか、なるほどの三つを読みます。",
            "返事は、まあ、そうですか、なるほどの三つを読みます。", id="complete-items",
        ),
        pytest.param(
            "２、Ｂの三択から選んでください。", "えー、２、Ｂの三択から選んでください。", id="choice-count",
        ),
        pytest.param(
            "まあ、分からないの二つから選びます。", "うーん、分からないの二つから選びます。", id="mixed-word",
        ),
        pytest.param("例は、まあ、さようならの二語です。", "例は、えっと、さようならの二語です。", id="long"),
        pytest.param(
            "この問題の選択肢は二つです。賛成です、うーん。",
            "この問題の選択肢は二つです。賛成です、まあ。", id="prefixed-pair",
        ),
        pytest.param(
            "第一問の答えは、うーん。第二問の答えは、まあ。",
            "第一問の答えは、まあ。第二問の答えは、うーん。", id="numbered-answers",
        ),
        pytest.param("選択肢は、Ｂ、Ｃから選びます。", "選択肢は、えー、Ｂ、Ｃから選びます。", id="choices"),
        pytest.param("例は、まあ、おやの二語です。", "例は、えー、おやの二語です。", id="two-words"),
        pytest.param(
            "感動詞は、まあ、うーん、おやです。", "感動詞は、えっと、えー、おやです。", id="consecutive",
        ),
        pytest.param("感動詞は、あら、おやです。", "感動詞は、まあ、あら、おやです。", id="embedded"),
        pytest.param(
            "アレを一語ずつひらがなで書きなさい。", "あの、アレを一語ずつひらがなで書きなさい。",
            id="katakana",
        ),
    ],
)
def test_different_lists_with_identical_context_keep_distinct_translations(tmp_path, short, full):
    _check_distinct_translations(tmp_path, "次の語を順番に読んでください。", short, full)


@pytest.mark.parametrize("first, second", [("えー、２、３", "２、えー、３"), ("２、えー、３", "２、３、えー")])
def test_reordering_three_characters_does_not_reuse_a_translation(tmp_path, first, second):
    _check_distinct_translations(tmp_path, "次の三文字を書きなさい。", first, second)


def test_reordering_lettered_answers_does_not_reuse_a_translation(tmp_path):
    _check_distinct_translations(
        tmp_path, "空欄に入れる感動詞を順に答えます。",
        "空欄ア、うーん、空欄イ、まあ。", "空欄ア、まあ、空欄イ、うーん。",
    )


def test_separate_instruction_does_not_merge_different_middle_answers(tmp_path):
    _check_distinct_translations(tmp_path, "次の三つを順に読みましょう。", "賛成です、うーん、反対です。", "賛成です、まあ、反対です。")


def _check_distinct_translations(tmp_path, instruction, short, full):
    intro = ["国語の問題です。", instruction]
    spoken = [*intro, short, *intro, full]

    async def scenario():
        config = AppConfig(vad=VadConfig(engine="energy", threshold=300))
        roster = Roster()
        students = {lang: RecordingSocket() for lang in ("en", "zh")}
        for lang, student in students.items():
            await roster.add(student, "student", lang)
        asr = FixedTextASR("")
        mt = FakeTranslationEngine(list(students))
        pipeline = Pipeline(roster, config, asr, mt)
        recorder = SessionRecorder(tmp_path, config.language_codes)
        pipeline.on_utterance = recorder.append_utterance
        pipeline.on_translation = recorder.append_translation
        await pipeline.set_accepting_audio(True)
        await pipeline.start()
        try:
            for text in spoken:
                asr._text = text
                await pipeline.feed_audio(np.concatenate([speech_pcm(2000, 1.0), silence_pcm(1.2)]).tobytes())
                await pipeline.drain(timeout=5)
            for sender in roster._senders.values():
                await asyncio.wait_for(sender._queue.join(), timeout=5)
        finally:
            await pipeline.stop()
        saved = recorder.write(final=True)
        rows = [
            json.loads(line) for line in (saved / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert [row["ja"] for row in rows] == spoken
        for lang, student in students.items():
            captions = [message for message in student.sent if message["type"] == "caption"]
            expected = [f"[{lang}] {text}" for text in spoken]
            assert [message["ja"] for message in captions] == spoken
            assert [message["text"] for message in captions] == expected
            assert [row["translations"][lang]["text"] for row in rows] == expected
            assert f"[{lang}] {full}" in (saved / f"transcript.{lang}.md").read_text(encoding="utf-8")
        assert sorted(mt.calls[-2:]) == [(full, "en"), (full, "zh")]

    asyncio.run(scenario())


@pytest.mark.parametrize("text", ["えーと、あのー", "えーと、えーと", "えーと、あのー。"])
def test_filler_only_utterances_preserve_original_without_punctuation_drift(text: str) -> None:
    assert strip_fillers_for_mt(text) == text
