"""文脈保持翻訳・任意教科用語ヒント・正規化キャッシュキー（#270）のユニットテスト。"""

from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from server.config import AppConfig, MtConfig
from server.caption_delivery import CaptionDelivery
from server.inference_process import ProcessInferenceRunner
from server.mt.base import TranslationEngine
from server.mt.cache import (
    CacheKey,
    TranslationCache,
    hash_context,
    normalize_source_for_cache,
)
from server.mt.glossary import glossary_digest, load_glossary
from server.mt.hymt_engine import HyMt2Engine, build_prompt, max_tokens_for
from server.roster import Roster
from tests.helpers import RecordingSocket, wait_for


class RecordingContextEngine(TranslationEngine):
    def __init__(self, glossary_hash: str = "") -> None:
        self.calls: list[tuple[str, str, tuple[str, ...]]] = []
        self._glossary_hash = glossary_hash

    @property
    def glossary_hash(self) -> str:
        return self._glossary_hash

    @property
    def model_version(self) -> str:
        return f"ctx-v1#{self._glossary_hash}" if self._glossary_hash else "ctx-v1"

    def translate(
        self, text_ja: str, target_lang: str, context: tuple[str, ...] = ()
    ) -> str:
        self.calls.append((text_ja, target_lang, context))
        return f"[{target_lang}|ctx={len(context)}] {text_ja}"

    def supported_languages(self) -> list[str]:
        return ["en", "zh"]


def test_load_glossary_skips_blank_and_comments(tmp_path: Path) -> None:
    path = tmp_path / "science.txt"
    path.write_text(
        "\n# comment line\n  光合成: photosynthesis / 光合作用  \n\n水半球=water hemisphere\n",
        encoding="utf-8",
    )
    entries = load_glossary(path)
    assert entries == ("光合成: photosynthesis / 光合作用", "水半球=water hemisphere")
    assert glossary_digest(entries) == glossary_digest(entries)
    assert len(glossary_digest(entries)) == 16
    assert load_glossary(None) == ()
    assert glossary_digest(()) == ""


def test_load_glossary_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_glossary(tmp_path / "missing.txt")


def test_mt_config_validates_context_range_and_resolves_glossary(tmp_path: Path) -> None:
    assert MtConfig().context_utterances == 2
    assert MtConfig().filler_removal is True
    assert MtConfig().glossary_file is None
    assert MtConfig().resolved_glossary_file() is None

    abs_path = tmp_path / "terms.txt"
    assert MtConfig(glossary_file=str(abs_path)).resolved_glossary_file() == abs_path
    rel = MtConfig(glossary_file="terms.txt").resolved_glossary_file()
    assert rel is not None and rel.is_absolute() and rel.name == "terms.txt"

    with pytest.raises(ValidationError):
        MtConfig(context_utterances=-1)
    with pytest.raises(ValidationError):
        MtConfig(context_utterances=6)


def test_build_prompt_fixed_glossary_prefix_and_readonly_context() -> None:
    plain = build_prompt("水は液体です。", "English")
    assert "Glossary" not in plain
    assert "Previous utterances" not in plain
    assert plain.endswith("水は液体です。")

    glossary = ("光合成: photosynthesis / 光合作用", "葉緑体: chloroplast / 叶绿体")
    context = ("今日は植物の仕組みを学びます。", "葉の中には葉緑体があります。")
    prompt = build_prompt("そこで光合成が行われます。", "English", context=context, glossary=glossary)

    idx_glossary = prompt.index("Glossary")
    idx_context = prompt.index("Previous utterances (context only, do not translate):")
    idx_target = prompt.index("Translate ONLY the following text into English")
    assert idx_glossary == 0
    assert idx_glossary < idx_context < idx_target
    assert prompt.endswith("そこで光合成が行われます。")
    assert "- 光合成: photosynthesis / 光合作用" in prompt
    assert "葉の中には葉緑体があります。" in prompt


@pytest.mark.parametrize("glossary", [(), ("降水量: precipitation",)])
def test_prompt_separates_the_previous_explanation_from_a_short_answer(glossary):
    context = ("年間の降水量を調べました。", "昨年の観測値は1247ミリメートルです。")
    prompt = build_prompt("ここまで", "English", context=context, glossary=glossary)
    background, delimiter, instruction = prompt.partition("\n\n---\n\n")
    assert delimiter and "\n".join(context) in background
    assert "1247" not in instruction
    assert instruction.split("\n\n")[-1] == "ここまで"
    assert "English" in instruction


@pytest.fixture
def same_answer_model() -> Mock:
    llm = Mock()
    llm.tokenize.return_value = [1]
    llm.create_chat_completion.return_value = {"choices": [{"message": {"content": "嗯，嗯。"}}]}
    return llm


@pytest.mark.parametrize(("lang", "source", "expected"), [
    ("zh", "空欄ア、うーん、空欄イ、まあ。", "空格ア填“うーん”，空格イ填“まあ”。"),
    ("zh", "空欄ア、まあ、空欄イ、うーん。", "空格ア填“まあ”，空格イ填“うーん”。"),
    ("zh", "設問A、えっと。設問B、あのー。", "题目A的答案是“えっと”，题目B的答案是“あのー”。"),
    ("zh-tw", "設問Ａ、んー、設問Ｂ、えーと。", "題目Ａ的答案是「んー」，題目Ｂ的答案是「えーと」。"),
])
def test_chinese_keeps_each_japanese_answer_with_its_label(tmp_path, same_answer_model, lang, source, expected):
    engine = HyMt2Engine(tmp_path, glossary=("光合成: 光合作用",))
    engine._llm = same_answer_model
    assert engine.translate(source, lang, ("感動詞を順に答えます。",)) == expected
    same_answer_model.create_chat_completion.assert_not_called()


@pytest.mark.parametrize(("lang", "label", "source"), [
    ("zh", "Simplified Chinese", "空欄ア、うーん、空欄イ、まあ、を比べてください。"),
    ("zh", "Simplified Chinese", "空欄ア、うーん、空欄イ、まあではありません。"),
    ("zh", "Simplified Chinese", "空欄ア、うーん、空欄イ、水。"),
    ("zh", "Simplified Chinese", "空欄1、まあ、空欄2、うーん。"),
    ("zh", "Simplified Chinese", "空欄ア、えっと、次のページです。"),
    ("zh", "Cantonese", "空欄ア、うーん、空欄イ、まあ。"),
    ("en", "English", "空欄ア、うーん、空欄イ、まあ。"),
])
def test_other_utterances_still_reach_model_with_hints(tmp_path, same_answer_model, lang, label, source):
    engine = HyMt2Engine(tmp_path, lang_labels={lang: label}, glossary=("水: water",))
    engine._llm = same_answer_model
    assert engine.translate(source, lang, ("練習です。",)) == "嗯，嗯。"
    prompt = same_answer_model.create_chat_completion.call_args.kwargs["messages"][0]["content"]
    assert prompt.endswith(source)
    assert label in prompt and "練習です。" in prompt and "水: water" in prompt


def test_hymt_engine_uses_target_only_token_budget_and_positional_context(tmp_path: Path) -> None:
    gguf = tmp_path / "Hy-MT2-1.8B-Q4_K_M.gguf"
    gguf.write_bytes(b"stub")
    glossary = ("光合成: photosynthesis / 光合作用",) * 20
    context = ("これはとても長い前の発話の文脈です。" * 10, "さらに二番目の長い文脈です。" * 10)

    engine_plain = HyMt2Engine(gguf)
    engine_gloss = HyMt2Engine(gguf, glossary=glossary)
    assert engine_plain.model_version != engine_gloss.model_version
    assert engine_gloss.glossary_hash == glossary_digest(glossary)

    llm = Mock()
    llm.tokenize.side_effect = lambda data, **kwargs: list(data)
    llm.create_chat_completion.return_value = {"choices": [{"message": {"content": "Photosynthesis."}}]}
    engine_gloss._llm = llm

    result = engine_gloss.translate("光合成です。", "en", context)
    assert result == "Photosynthesis."

    # 出力上限は対象発話だけから計算し、文脈・用語ヒントで膨らませない。
    llm.tokenize.assert_any_call("光合成です。".encode("utf-8"), add_bos=False, special=False)
    expected_max_tokens = max_tokens_for(len("光合成です。".encode("utf-8")), 512)
    assert llm.create_chat_completion.call_args.kwargs["max_tokens"] == expected_max_tokens

    sent_prompt = llm.create_chat_completion.call_args.kwargs["messages"][0]["content"]
    assert sent_prompt.startswith("Glossary")
    assert sent_prompt.endswith("光合成です。")


@pytest.mark.parametrize("long_dictionary", [True, False])
def test_translation_fits_context_window_without_losing_target_or_relevant_hint(tmp_path, long_dictionary):
    gguf = tmp_path / "model.gguf"
    gguf.touch()
    glossary = tuple(f"項目{i}: item number {i}" for i in range(500)) if long_dictionary else ()
    hint = "光合成: photosynthesis"
    engine = HyMt2Engine(gguf, glossary=(*glossary, hint))
    backend = Mock()
    backend.tokenize.side_effect = lambda data, **kwargs: list(data.decode("utf-8"))
    backend.create_chat_completion.return_value = {"choices": [{"message": {"content": "Photosynthesis."}}]}
    engine._llm = backend
    previous = "古い説明。" if long_dictionary else "古い説明。" * 400
    recent = "今日は植物の話です。"
    target = "それでは光合成について説明します。"

    for text, context in [("こんにちは。", ()), (target, (previous, recent))]:
        engine.translate(text, "en", context)
        sent = backend.create_chat_completion.call_args.kwargs
        prompt = sent["messages"][0]["content"]
        assert len(prompt) + sent["max_tokens"] <= 2048
        assert sent["max_tokens"] == max_tokens_for(len(text), 512)
        assert prompt.endswith(text)
        if context:
            assert hint in prompt
            assert recent in prompt


def test_prompt_budget_keeps_short_context_and_checks_four_byte_characters(tmp_path):
    gguf = tmp_path / "model.gguf"
    gguf.touch()
    backend = Mock()
    backend.tokenize.side_effect = lambda data, **kwargs: list(data)
    backend.create_chat_completion.return_value = {"choices": [{"message": {"content": "OK"}}]}
    source = "地図です。"
    hint = ("地図: map",)
    recent = "この記号に注目。"
    for glossary in ((), hint):
        engine = HyMt2Engine(gguf, glossary=glossary)
        engine._llm = backend
        for lang, label, history in [
            ("en", "English", ()),
            ("zh", "Simplified Chinese", ("🗺" * 480, recent)),
            ("en", "English", ("🗺", recent)),
        ]:
            engine.translate(source, lang, history)
            args = backend.create_chat_completion.call_args.kwargs
            prompt = args["messages"][0]["content"]
            kept = (recent,) if lang == "zh" else history
            assert prompt == build_prompt(source, label, context=kept, glossary=glossary)
            assert len(prompt.encode("utf-8")) + args["max_tokens"] + 32 <= 2048


def test_process_inference_runner_accepts_positional_context_arg(tmp_path: Path) -> None:
    gguf = tmp_path / "Hy-MT2-1.8B-Q4_K_M.gguf"
    gguf.write_bytes(b"stub")
    engine = HyMt2Engine(gguf)
    runner = ProcessInferenceRunner(engine, lambda: engine, startup_timeout_s=5.0, name="mt")

    method, args = runner._operation(partial(engine.translate, "次へ進みます。", "en", ("前の発話です。",)))
    assert method == "translate"
    assert args == ("次へ進みます。", "en", ("前の発話です。",))


def test_cache_normalization_and_context_glossary_separation() -> None:
    assert normalize_source_for_cache("  ＨＴＴＰ　２００  ") == "HTTP 200"
    assert normalize_source_for_cache("ｶﾞｽ") == "ガス"
    assert normalize_source_for_cache("光合成　\t 実験") == "光合成 実験"
    assert hash_context(()) == ""
    assert hash_context(("　Ａ　",)) == hash_context(("A",))
    assert hash_context(("A",)) != hash_context(("B",))

    cache = TranslationCache(maxsize=10)
    k_base = CacheKey("同じ文です。", "ja", "en", "hy-mt2", "v1", context_hash="aaa", glossary_hash="g1")
    cache.put(k_base, "Same sentence.")

    assert cache.get(CacheKey("同じ文です。", "ja", "en", "hy-mt2", "v1", context_hash="bbb", glossary_hash="g1")) is None
    assert cache.get(CacheKey("同じ文です。", "ja", "en", "hy-mt2", "v1", context_hash="aaa", glossary_hash="g2")) is None
    assert cache.get(k_base) == "Same sentence."


def test_caption_delivery_context_window_replay_and_cache_isolation() -> None:
    async def noop_overload(_code, _msg) -> None:
        pass

    async def scenario() -> None:
        config = AppConfig(mt=MtConfig(engine="hy-mt2", context_utterances=2, cache_size=32))
        roster = Roster()
        en_sock = RecordingSocket()
        await roster.add(en_sock, "student", "en")

        mt = RecordingContextEngine(glossary_hash="abcd1234abcd1234")
        delivery = CaptionDelivery(roster, config, mt, noop_overload)
        delivery.start()
        try:
            u1 = delivery.history.append(t_start=0, t_end=1, text_ja="一文目です。", asr_ms=10)
            await delivery.publish(u1, closed_at=0.0)
            await delivery.drain(timeout=5)

            u2 = delivery.history.append(t_start=2, t_end=3, text_ja="えーと、二文目です。", asr_ms=10)
            await delivery.publish(u2, closed_at=0.0)
            await delivery.drain(timeout=5)

            u3 = delivery.history.append(t_start=4, t_end=5, text_ja="三文目です。", asr_ms=10)
            await delivery.publish(u3, closed_at=0.0)
            await delivery.drain(timeout=5)

            # 4文目は3文目と同一原文だが、直前文脈が異なるためキャッシュは別扱いになる
            u4 = delivery.history.append(t_start=6, t_end=7, text_ja="三文目です。", asr_ms=10)
            await delivery.publish(u4, closed_at=0.0)
            await delivery.drain(timeout=5)

            assert mt.calls == [
                ("一文目です。", "en", ()),
                ("二文目です。", "en", ("一文目です。",)),
                ("三文目です。", "en", ("一文目です。", "二文目です。")),
                ("三文目です。", "en", ("二文目です。", "三文目です。")),
            ]

            # 言語切替/復元時は各発話の seq より前の履歴だけを使う（未来の発話を文脈に混ぜない）
            zh_sock = RecordingSocket()
            zh_student = await roster.add(zh_sock, "student", "zh")
            await delivery.replay_history(zh_student, last_seq=0)
            await delivery.drain(timeout=5)

            zh_calls = [call for call in mt.calls if call[1] == "zh"]
            assert zh_calls == [
                ("一文目です。", "zh", ()),
                ("二文目です。", "zh", ("一文目です。",)),
                ("三文目です。", "zh", ("一文目です。", "二文目です。")),
                ("三文目です。", "zh", ("二文目です。", "三文目です。")),
            ]

            # 時限リセット後は履歴とキャッシュが初期化され、前時限の文脈を引き継がない
            delivery.reset_lesson()
            u_new = delivery.history.append(t_start=0, t_end=1, text_ja="  三文目です。　", asr_ms=10)
            await delivery.publish(u_new, closed_at=0.0)
            await delivery.drain(timeout=5)
            assert mt.calls[-2:] == [("三文目です。", "en", ()), ("三文目です。", "zh", ())]
        finally:
            await delivery.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("history_resend", [1, 2, 50])
def test_evicted_context_cannot_reuse_a_translation_from_the_start_of_the_lesson(history_resend):
    async def overload(code, _msg):
        pytest.fail(code)

    async def scenario():
        config = AppConfig(history_resend=history_resend)
        roster = Roster()
        socket = RecordingSocket()
        student = await roster.add(socket, "student", "zh")
        mt = RecordingContextEngine()
        captions = CaptionDelivery(roster, config, mt, overload)
        texts = ["１番ははしです。", "えーと、川を渡る橋の話です。", "1番ははしです。"]
        texts.extend(f"次は{i}番です。" for i in range(2, history_resend + 1))
        captions.start()
        try:
            for i, text in enumerate(texts):
                utterance = captions.history.append(t_start=i, t_end=i + 1, text_ja=text, asr_ms=10)
                await captions.publish(utterance, closed_at=0.0)
                await captions.drain(timeout=5)
                if i == 0:
                    captions.set_language(student, "en")
                    await captions.drain(timeout=5)

            assert captions.history.history_from == 3
            captions.set_language(student, "zh")
            await captions.drain(timeout=5)
            await wait_for(socket, "caption", lang="zh", seq=len(texts))
            restored = [
                m for m in socket.sent if m["type"] == "caption" and m["lang"] == "zh"
            ]
            assert [m["seq"] for m in restored] == [1, *range(3, len(texts) + 1)]
            assert restored[1]["text"] == f"[zh|ctx=2] {texts[2]}"
            for lang in ("en", "zh"):
                assert (texts[2], lang, (texts[0], "川を渡る橋の話です。")) in mt.calls
        finally:
            await captions.stop()
            await roster.aclose()

    asyncio.run(scenario())


def test_caption_delivery_normalized_cache_hit_on_identical_context() -> None:
    async def noop_overload(_code, _msg) -> None:
        pass

    async def scenario() -> None:
        config = AppConfig(mt=MtConfig(engine="hy-mt2", context_utterances=0, cache_size=32))
        roster = Roster()
        await roster.add(RecordingSocket(), "student", "en")
        mt = RecordingContextEngine()
        delivery = CaptionDelivery(roster, config, mt, noop_overload)
        delivery.start()
        try:
            u1 = delivery.history.append(t_start=0, t_end=1, text_ja="ＨＴＴＰ　２００", asr_ms=10)
            await delivery.publish(u1, closed_at=0.0)
            await delivery.drain(timeout=5)

            u2 = delivery.history.append(t_start=2, t_end=3, text_ja="  HTTP 200 ", asr_ms=10)
            await delivery.publish(u2, closed_at=0.0)
            await delivery.drain(timeout=5)

            assert len(mt.calls) == 1
            assert delivery.metrics().cache.hits == 1
        finally:
            await delivery.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("context_size", [0, 1])
def test_translation_cache_keeps_exponents_in_text_and_context(context_size):
    async def scenario():
        config = AppConfig(mt=MtConfig(context_utterances=context_size, cache_size=32))
        roster = Roster()
        socket = RecordingSocket()
        await roster.add(socket, "student", "en")
        mt = RecordingContextEngine()
        delivery = CaptionDelivery(roster, config, mt, lambda *_: asyncio.sleep(0))
        delivery.start()
        texts = ["2³を計算します。", "23を計算します。"]
        if context_size:
            texts = [texts[0], "この値です。", texts[1], "この値です。"]
        try:
            for i, text in enumerate(texts):
                u = delivery.history.append(t_start=i, t_end=i + 1, text_ja=text, asr_ms=1)
                await delivery.publish(u, closed_at=0)
                await delivery.drain(timeout=3)
        finally:
            await delivery.stop()
            await roster.aclose()

        assert mt.calls == [
            (text, "en", tuple(texts[max(0, i - context_size):i])) for i, text in enumerate(texts)
        ]
        assert [m["text"].split("] ", 1)[1] for m in socket.sent if m["type"] == "caption"] == texts

    asyncio.run(scenario())


def test_caption_delivery_accepts_minimal_startup_stub_without_translate() -> None:
    class StartupOnlyStub:
        model_version = "stub"

        def warmup(self) -> None:
            pass

    async def noop_overload(_code, _msg) -> None:
        pass

    config = AppConfig(mt=MtConfig(engine="fake", glossary_file="nonexistent_glossary.txt"))
    delivery = CaptionDelivery(Roster(), config, StartupOnlyStub(), noop_overload)  # type: ignore[arg-type]
    assert delivery._mt_accepts_context is False
    assert delivery._glossary_hash == ""


def test_caption_delivery_uses_engine_glossary_hash_even_when_empty(tmp_path: Path) -> None:
    async def noop_overload(_code, _msg) -> None:
        pass

    gguf = tmp_path / "model.gguf"
    gguf.write_bytes(b"x")
    glossary_file = tmp_path / "terms.txt"
    glossary_file.write_text("光合成: photosynthesis\n", encoding="utf-8")

    config = AppConfig(mt=MtConfig(engine="hy-mt2", glossary_file=str(glossary_file)))
    engine = HyMt2Engine(gguf, glossary=())
    delivery = CaptionDelivery(Roster(), config, engine, noop_overload)
    assert delivery._glossary_hash == ""


def test_mt_engine_factory_snapshots_glossary_for_subprocess_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server import engines

    gguf = tmp_path / "model.gguf"
    gguf.write_bytes(b"x")
    glossary_file = tmp_path / "terms.txt"
    glossary_file.write_text("光合成: photosynthesis\n", encoding="utf-8")

    monkeypatch.setattr(engines, "require_model_files", lambda *args, **kwargs: None)
    config = AppConfig(
        models={"dir": str(tmp_path)},
        mt=MtConfig(
            engine="hy-mt2",
            glossary_file=str(glossary_file),
            hy_mt2={"gguf_path": "model.gguf"},
        ),
    )
    first = engines.build_mt_engine(config)
    factory = engines.mt_engine_factory(config, first)

    glossary_file.unlink()
    restarted = factory()
    assert isinstance(first, HyMt2Engine)
    assert isinstance(restarted, HyMt2Engine)
    assert restarted.glossary == ("光合成: photosynthesis",)
    assert restarted.glossary_hash == first.glossary_hash
    assert restarted.model_version == first.model_version
