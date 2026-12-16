"""ASR テキストの末尾がどういう「切れ目」かを分類する（#27 / Parapper R-3）。

Turn を確定してよいのは末尾が **文として終わっている**ときだけ。
文中の境界では絶対に分割しない、が不変条件。

    StrongEnd     句点で終わる                    → 即確定
    PredicateEnd  用言の終止形（〜ます / 〜です）   → 即確定
    NormalEnd     名詞・感動詞など                 → morph戦略なら継続
    ClauseWeak    読点・接続助詞（〜ので / 〜けど） → 継続
    Reject        助詞止め・条件形                 → 継続

**句読点より継続マーカーを優先する。** whisper は「単独で書き起こした断片」の末尾に
句点を付ける癖があり（#24 のベースライン実測: `次回はですね。`）、`。` は
「文が終わった」証拠ではなく「セグメントが終わった」証拠でしかない。
先に語幹の継続マーカーを見て、それが無いときだけ句点を信用する。

分類器は差し替え可能なシームにしてある。#28 で ReazonSpeech K2（句読点を出さない）を
採ったときの実測では、**このシームを使う必要は無かった** — `predicate_end` が
`strong_end` の役目をそのまま引き受け、区切りは whisper 版と1件も違わなかった。
形態素解析器版が要るとすれば、敬体で終わらない話し言葉（`〜だ`/`〜である` 調・
体言止め）が実授業で問題になったときで、そのときはここに差し込む。呼び出し側は変えない。
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Protocol


class BoundaryClass(Enum):
    """末尾の切れ目の強さ。`ends_turn` が「ここで Turn を確定してよいか」。"""

    STRONG_END = "strong_end"
    PREDICATE_END = "predicate_end"
    NORMAL_END = "normal_end"
    CLAUSE_WEAK = "clause_weak"
    REJECT = "reject"

    @property
    def ends_turn(self) -> bool:
        """morph 戦略で Turn を即確定してよいクラスか。

        NormalEnd を継続側に置くのは Parapper R-3 の morph 戦略に合わせたもの。
        「はい」「えーと」「それでは」のような感動詞・名詞止めは、
        後続がある可能性が高い（#24 実測の hes-03 がまさにこの形）。
        """
        return self in (BoundaryClass.STRONG_END, BoundaryClass.PREDICATE_END)


class BoundaryClassifier(Protocol):
    def classify(self, text: str) -> BoundaryClass: ...


# 末尾から剥がす閉じ括弧・引用符。句点判定でもこれを剥がした直前の文字を見る
_CLOSING_BRACKETS = "」』）)］]】\"'”’"
# 末尾から剥がす記号。剥がした残り（語幹）に対して継続マーカーを判定する
_TRAILING = "。、，,．.！？!?" + _CLOSING_BRACKETS + "　 \t\r\n"
# 句点として扱う文字（閉じ括弧を剥がした元テキストで判定する）
_SENTENCE_FINAL = "。！？!?．."
_QUESTION_MARKS = "？?"

# 継続マーカー: ここで切ると文が途中で割れる。**句点判定より先に見る**
#
# `ですね` / `ますね` を継続に入れているのが要点。終助詞「ね」を StrongEnd に
# 入れると、授業の話し言葉に頻出する「この部分がですね……」を必ず割ってしまう
# （#24 実測 hes-02）。「そうですね。」のような正当な文末は force_silence_ms の
# 経過で確定するので、失うのは遅延だけで、分割は失わない。
_CLAUSE_WEAK_TAILS = (
    "ですね",
    "ますね",
    "ですけど",
    "ますけど",
    "ですが",
    "ますが",
    "けれども",
    "けれど",
    "けども",
    "けど",
    "だけど",
    "ので",
    "んで",
    "のに",
    "から",
    "ながら",
    "たり",
    "とか",
    "まして",
    "でして",
    # 動詞のテ形。文中で最も多い継続形（「光のエネルギーを使って」）。
    # 「立て」等の命令形と衝突しうるが、授業の話し言葉では継続の方が圧倒的に多い
    "て",
)

# 連体修飾専用で文末にならない表現（`〜する` / `〜なる` で終わるため _VERB_FINAL に誤爆する）
_ADNOMINAL_TAILS = (
    "に関する",
    "に対する",
    "に相当する",
    "に該当する",
    "に属する",
    "に由来する",
    "に起因する",
    "を要する",
    "を前提とする",
    "からなる",
)

# 間接疑問節（後ろに「確認します」「見てみましょう」等が続く）。明示的な疑問符が無いときだけ継続側へ倒す
_INDIRECT_QUESTION_TAILS = (
    "かどうか",
    "がないか",
    "はないか",
    "ていないか",
    "でないか",
    "があるか",
    "がいるか",
    "ているか",
)

# 助詞・条件形止め。文法的に確実に続きがある
_REJECT_TAILS = (
    "ならば",
    "なら",
    "たら",
    "れば",
    "えば",
    "けば",
    "せば",
    "てば",
    "ねば",
    "べば",
    "めば",
)
# 1文字の助詞止め（語幹が1文字だけのときは助詞と見なさない）
_REJECT_PARTICLES = "はがをにへともやのかでし"

# 感動詞・接続詞のフィラー。末尾の1文字がたまたま助詞と同じでも助詞止めではない
# （「えーと」の「と」、「それでは」の「は」）。分類名を実態に合わせるためだけの表で、
# NormalEnd も Reject も morph 戦略では同じく「継続」になる
_FILLERS = (
    "えーと",
    "えっと",
    "ええと",
    "えー",
    "あのー",
    "あの",
    "そのー",
    "その",
    "まあ",
    "はい",
    "それでは",
    "では",
    "さて",
    "ええ",
)

# 末尾が「だ」の副詞・接続詞・名詞（#34）。**常体の言い切り「〜だ」を足した副作用の穴埋め**で、
# 先に抜かないと「ただ」「まだ」「からだ」等が言い切りと誤判定され、続きがあるのに確定してしまう。
# `plain_forms` が真のときだけ効く（「〜だ」を足していなければ塞ぐ穴も無い）
_PLAIN_FILLERS = (
    "ただ",
    "まだ",
    "からだ",
    "あいだ",
    "なみだ",
    "はだ",
    "むだ",
    "えだ",
    "くだ",
    "ひだ",
    "ふだ",
)

# 語末が「だ」だが断定の助動詞ではない語（接尾一致）。
# 「温度が上がるからだ」「そのままだ」のような正当な断定形を潰さないよう文脈付きで絞る
_NON_COPULA_DA_TAILS = (
    "ただ",
    "まだまだ",
    "いまだ",
    "はまだ",
    "もまだ",
    "がまだ",
    "でまだ",
    "にまだ",
    "のからだ",
    "あいだ",
    "なみだ",
    "のはだ",
    "むだ",
    "のえだ",
    "のくだ",
    "のひだ",
    "のふだ",
)

# 疑問の終止形。末尾の「か」は助詞止め判定より先に見ないと Reject に落ちる
_INTERROGATIVE_TAILS = (
    "ますか",
    "ですか",
    "ましたか",
    "でしたか",
    "でしょうか",
    "ませんか",
    "ましょうか",
)

# 常体の疑問形（#34）。「分かったか」の「か」は `_REJECT_PARTICLES` にあるので、
# **助詞止め判定より前**にこれを見ないと Reject に落ちる。ひらがな1文字の一致は
# 採らない（「とか」「何人か」「いくつか」を疑問形と読ませないため）
_PLAIN_INTERROGATIVE = re.compile(r"[ぁ-んァ-ヴ一-龠々]{2,}(?:た|る|い|の|ん)か$")

# 終止形（用言の言い切り）。ここで切ってよい
_PREDICATE_TAILS = (
    "ませんでした",
    "ましょうよ",
    "ましょう",
    "でしょうよ",
    "でしょう",
    "くださいよ",
    "ください",
    "くださる",
    "ましたよ",
    "ました",
    "ませんよ",
    "ません",
    "でしたよ",
    "でした",
    "であります",
    "である",
    "ますよ",
    "ます",
    "ですよ",
    "です",
    "なさい",
    "だった",
    "かった",
    "なかった",
    "ない",
)

# 常体（〜だ調）の終止形（#34）。敬体で終わらない発話を取りこぼしていた。
# **体言止め（NormalEnd）はここに入れない** — 「じゃあ次、教科書」（完結）と
# 「教科書」（言いよどみ）は表層では区別できず、確定側に寄せると文中で割れる。
# 長い順に並べる必要はない（一致判定は最長のものを採る）
_PLAIN_PREDICATE_TAILS = (
    # 漢字表記の敬語。ReazonSpeech は「前に出てきて下さい」と漢字で書くことがあり、
    # ひらがなだけを表に載せていたせいで1件取りこぼしていた
    "下さいよ",
    "下さい",
    "下さる",
    # 授業で頻出する意志形・勧誘形・終助詞つき常体
    "しよう",
    "いこう",
    "行こう",
    "見よう",
    "みよう",
    "考えよう",
    "覚えよう",
    "始めよう",
    "はじめよう",
    "調べよう",
    "まとめよう",
    "進めよう",
    "いいよ",
    "ないよ",
    # 常体（〜だ調）
    "だろう",
    "だろ",
    "だな",
    "だぞ",
    "だよ",
    "ぞ",
    "だ",
)
# 常体の動詞・形容詞＋終助詞「よ」（「見えるよ」「分かったよ」「難しいよ」）
_PLAIN_FINAL_YO = re.compile(r"[ぁ-んァ-ヴ一-龠々]{2,}(?:る|た|い)よ$")
# 動詞の終止形（ウ段で終わる漢字＋かな、または「する」「した」など）。
# 形態素解析器なしの近似なので、ひらがな1文字だけの一致は採らない
_VERB_FINAL = re.compile(r"(?:[ぁ-んァ-ヴ一-龠々]{2,})(?:する|した|しない|なる|なった|いる|いた|ある|あった)$")


def _stem(text: str) -> str:
    """末尾の句読点・閉じ括弧・空白を剥がした語幹。"""
    return text.rstrip(_TRAILING)


def _strip_closing(raw: str) -> str:
    return raw.rstrip(_CLOSING_BRACKETS + "　 \t\r\n")


def _ends_with_sentence_final(raw: str) -> bool:
    core = _strip_closing(raw)
    return bool(core) and core[-1] in _SENTENCE_FINAL


def _ends_with_question_mark(raw: str) -> bool:
    core = _strip_closing(raw)
    return bool(core) and core[-1] in _QUESTION_MARKS


class SurfaceBoundaryClassifier:
    """形態素解析器を使わない表層（文字列）判定。

    句読点を手がかりに使うが、**それだけに依存してはいない**。ReazonSpeech K2 は
    句読点を出さないので StrongEnd が1件も取れないが（#28 実測: strong_end 0回）、
    日本語の敬体が `〜です`/`〜ます`/`〜ください` で終わるため PredicateEnd(15回) が
    その役目を引き受け、区切りの結果は whisper 版と1件も違わなかった。

    `plain_forms=False` は **#34 以前の挙動**（敬体しか言い切りと認めない）を再現する。
    A/B の対照群としてだけ使うもので、出荷既定は `True`。
    """

    def __init__(self, *, plain_forms: bool = True) -> None:
        # 常体（〜だ調）と漢字表記の敬語を言い切りと認めるか（#34）。
        # 表を差し替えるのではなくフラグ1つにしてあるのは、対照群が
        # 「#34 の追加ぶんだけを外したもの」であることをコードで保証するため
        self._plain_forms = plain_forms

    def classify(self, text: str) -> BoundaryClass:
        raw = text.strip()
        if not raw:
            # 空文字は「切れ目が無い」= 継続扱い。空の Turn を確定させない
            return BoundaryClass.REJECT

        stem = _stem(raw)
        if not stem:
            # 記号だけ。分割の根拠にはしない
            return BoundaryClass.REJECT

        ends_sentence = _ends_with_sentence_final(raw)
        ends_question = _ends_with_question_mark(raw)

        # 0) フィラー（感動詞・接続詞）。助詞止めに誤分類されないよう先に抜く
        if not ends_question:
            if stem in _FILLERS:
                return BoundaryClass.NORMAL_END
            if self._plain_forms and stem in _PLAIN_FILLERS:
                return BoundaryClass.NORMAL_END

        # 1) 疑問の終止形。「〜ますか」の「か」を助詞止めと読ませない
        if stem.endswith(_INTERROGATIVE_TAILS):
            return BoundaryClass.STRONG_END if ends_sentence else BoundaryClass.PREDICATE_END
        # 間接疑問節（「問題がないか」「使えるかどうか」）は明示的疑問符が無い限り継続扱い
        if not ends_question and stem.endswith(_INDIRECT_QUESTION_TAILS):
            return BoundaryClass.CLAUSE_WEAK
        # 常体の疑問形（#34）。ここも助詞止め判定より前でなければ「か」で Reject に落ちる
        if self._plain_forms and _PLAIN_INTERROGATIVE.search(stem):
            return BoundaryClass.STRONG_END if ends_sentence else BoundaryClass.PREDICATE_END

        # 2) 継続マーカーが最優先（句点より先）
        if stem.endswith(_CLAUSE_WEAK_TAILS) or stem.endswith(_ADNOMINAL_TAILS):
            return BoundaryClass.CLAUSE_WEAK
        if stem.endswith(_REJECT_TAILS):
            return BoundaryClass.REJECT
        # 明示的な疑問符（「いいの？」「どうするの？」「それで？」）は1文字助詞止めより優先する
        if ends_question:
            return BoundaryClass.STRONG_END
        if len(stem) >= 2 and stem[-1] in _REJECT_PARTICLES:
            return BoundaryClass.REJECT

        # 3) 剥がす前に句点で終わっていたか（継続マーカーが無いときだけ信用する）
        if ends_sentence:
            return BoundaryClass.STRONG_END

        # 4) 用言の終止形
        if stem.endswith(_PREDICATE_TAILS) or _VERB_FINAL.search(stem):
            return BoundaryClass.PREDICATE_END
        # 常体の言い切りと漢字表記の敬語（#34）
        if self._plain_forms:
            if stem.endswith(_PLAIN_PREDICATE_TAILS) and not stem.endswith(_NON_COPULA_DA_TAILS):
                return BoundaryClass.PREDICATE_END
            if _PLAIN_FINAL_YO.search(stem):
                return BoundaryClass.PREDICATE_END

        # 5) 名詞・感動詞など。morph 戦略では継続側に置く。
        # **体言止めをここから確定側へ動かさないこと**（#34 の判断）。「じゃあ次、教科書」
        # （完結）と「教科書」（言いよどみ）は表層では区別できず、確定側に寄せると
        # 文中で割れる（プロトタイプ実測: 追加台本 taigen-01 で2件）。
        # 体言止めを扱うには形態素解析器が要る＝別の問い
        return BoundaryClass.NORMAL_END


def build_boundary_classifier(kind: str = "surface") -> BoundaryClassifier:
    """設定から分類器を作る。形態素解析器版が要るようになればここに増える。"""
    if kind == "surface":
        return SurfaceBoundaryClassifier()
    if kind == "surface-polite-only":
        # #34 の A/B 用の対照群（敬体しか言い切りと認めない = #34 以前の挙動）。
        # **出荷既定は `surface`**。config.yaml でこちらを選ぶ理由は無い
        return SurfaceBoundaryClassifier(plain_forms=False)
    raise ValueError(f"未知の境界分類器: {kind}")
