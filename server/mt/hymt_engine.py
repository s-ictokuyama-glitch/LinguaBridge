"""Hy-MT2-1.8B（llama.cpp / GGUF int4）による TranslationEngine 実装（イシュー#12）。

品質重視のエンジンで判断ゲート①の既定（docs/bench/2026-07-07-bench.md）。
配布元は tencent/Hy-MT2-1.8B-GGUF（Apache-2.0）。プロンプト形式はモデルカードに従う。

デコードは **貪欲（temperature=0）が既定**（#26 B-5 の実測で決定 —
docs/bench/2026-08-23-hymt-tuning.md）。モデルカードの推奨はサンプリングだが、
往復翻訳での品質差は測定できず遅延も変わらない一方、同一入力で同じ訳が出る割合が
100%（サンプリングは55%）になる。翻訳キャッシュ（#26 B-4）は最初に出た訳を固定するので、
固定するなら乱数の1サンプルより argmax の方がよい。

**ただし決定性は保証ではない**。同一入力の連続呼び出しでは安定するが、直前の呼び出しが
変わると出力が変わる例を観測している（llama.cpp はプロンプトの共通接頭辞を KV キャッシュ
から再利用する）。**訳文を文字列一致で検査するテストは書かないこと**。
`config.yaml` の `mt.hy_mt2.temperature` を 0 より大きくすればサンプリングに戻せる。
"""

from __future__ import annotations

import logging
import math
import re
from pathlib import Path
from typing import Any

from server.hardware import MtOffload, select_llama_gpu_layers
from server.mt.base import TranslationEngine
from server.mt.filler import FILLERS
from server.mt.glossary import glossary_digest
from server.mt.languages import HYMT_LANG_LABELS
from server.model_files import TRANSLATION_GUIDANCE, TranslationModelError

logger = logging.getLogger("server.mt")

# サンプリング時のみ効くパラメータ（モデルカード推奨値）。貪欲では無視される
TOP_P = 0.6
TOP_K = 20
REPEAT_PENALTY = 1.05
CONTEXT_TOKENS = 2048
CHAT_TEMPLATE_TOKENS = 32  # GGUFの単一userメッセージを囲む制御トークンの予約枠

# 出力上限の算出（#26 B-7）。翻訳の出力長は入力長にほぼ比例するので、
# 「入力トークン数 × 係数 + 余白」で頭を押さえる。ASR が壊れた入力を出したときの
# 暴走生成が、入力の長さに見合った時間で必ず止まるようにするのが目的。
# 係数は日本語→英語の膨張（1トークンあたり概ね1〜1.5トークン）に余裕を見た値
OUTPUT_TOKEN_RATIO = 2.0
OUTPUT_TOKEN_MARGIN = 24
MIN_MAX_TOKENS = 32  # 「はい」のような極端に短い入力でも訳文が切れないための下限

_ANSWER_FIELD = re.compile(
    r"(空欄|設問)([ァ-ヶA-Za-zＡ-Ｚａ-ｚ])\s*[、，,]\s*([ぁ-ゖー]+)\s*([、，,。．]|\Z)\s*"
)


def _chinese_answer_list(text: str, traditional: bool) -> str | None:
    """感動詞が解答そのものなら、同じ中国語に訳され得る語を原文で引用する。"""
    question = "題目" if traditional else "题目"
    fields: list[str] = []
    offset = 0
    while offset < len(text):
        match = _ANSWER_FIELD.match(text, offset)
        if match is None:
            return None
        heading, mark, word, separator = match.groups()
        offset = match.end()
        if word not in FILLERS or (offset == len(text) and separator in ("、", "，", ",")):
            return None
        quoted = f"「{word}」" if traditional else f"“{word}”"
        prefix = f"空格{mark}填" if heading == "空欄" else f"{question}{mark}的答案是"
        fields.append(prefix + quoted)
    if len(fields) < 2:
        return None
    return "，".join(fields) + "。"


def build_prompt(
    text_ja: str,
    lang_label: str,
    *,
    context: tuple[str, ...] = (),
    glossary: tuple[str, ...] = (),
) -> str:
    """モデルカード記載の翻訳指示プロンプト。

    教科用語ヒントがある場合は先頭に固定接頭辞として配置し、
    llama.cpp の KV キャッシュが発話間で接頭辞を再利用できるようにする。
    """
    if not glossary and not context:
        return (
            f"Translate the following text into {lang_label}. Note that you should "
            f"only output the translated result without any additional explanation: {text_ja}"
        )
    parts: list[str] = []
    if glossary:
        terms = "\n".join(f"- {entry}" for entry in glossary)
        parts.append(f"Glossary (use these terms when applicable):\n{terms}")
    if context:
        prev = "\n".join(context)
        parts.append(f"Previous utterances (context only, do not translate):\n{prev}")
        # 短い応答の代わりに過去の説明を訳さないよう、指示と対象を別段落にする。
        parts.append("---")
        parts.append(f"Translate ONLY the following text into {lang_label}, without explanation:\n\n{text_ja}")
    else:
        parts.append(
            f"Translate ONLY the following text into {lang_label}. Note that you should "
            f"only output the translated result without any additional explanation: {text_ja}"
        )
    return "\n\n".join(parts)


def max_tokens_for(input_tokens: int, cap: int) -> int:
    """入力トークン数から出力上限を決める（#26 B-7）。

    固定の 512 だと、短い発話でも数百トークンぶんの暴走生成を許してしまう
    （1トークンあたり数十msなので、そのまま遅延になる）。
    """
    if cap < MIN_MAX_TOKENS:
        raise ValueError(f"max_tokens_cap は {MIN_MAX_TOKENS} 以上にすること（got {cap}）")
    estimated = math.ceil(max(0, input_tokens) * OUTPUT_TOKEN_RATIO) + OUTPUT_TOKEN_MARGIN
    return max(MIN_MAX_TOKENS, min(cap, estimated))


def load_cpu_backends() -> None:
    """配布パッケージの llama.cpp（GGML_BACKEND_DL・CPU 判定版、#52）の CPU バックエンドを読み込む。

    この作りでは CPU 向けの処理が命令セットごとの ggml-cpu-*.dll に分かれ、実行時にその CPU で
    動くものを選んで読む。llama.cpp 自身は python.exe の隣とカレントしか探さないので、
    llama_cpp\\lib を指定して先に読ませる。CPU バックエンドを静的に持つビルド（pip の
    ビルド済み wheel）では登録済みなので何もしない。
    """
    import ctypes

    import llama_cpp

    lib_dir = Path(llama_cpp.__file__).parent / "lib"
    ggml = ctypes.CDLL(str(lib_dir / "ggml.dll"))
    ggml.ggml_backend_reg_count.restype = ctypes.c_size_t
    if ggml.ggml_backend_reg_count() > 0:
        return
    ggml.ggml_backend_load_all_from_path.argtypes = [ctypes.c_char_p]
    ggml.ggml_backend_load_all_from_path(str(lib_dir).encode("utf-8"))
    if ggml.ggml_backend_reg_count() == 0:
        raise RuntimeError(f"llama.cpp の CPU バックエンド（ggml-cpu-*.dll）を {lib_dir} から読めませんでした")


class HyMt2Engine(TranslationEngine):
    def __init__(
        self,
        gguf_path: Path,
        threads: int = 4,
        temperature: float = 0.0,
        max_tokens_cap: int = 512,
        glossary: tuple[str, ...] = (),
        *,
        lang_labels: dict[str, str] | None = None,
        threads_batch: int | None = None,
        n_batch: int = 512,
        offload: MtOffload = "cpu",
        n_gpu_layers: int = 0,
    ) -> None:
        if not gguf_path.exists():
            raise FileNotFoundError(
                f"翻訳モデルが見つからない: models\n{TRANSLATION_GUIDANCE}"
            )
        self._gguf_path = gguf_path
        self._threads = threads
        self._threads_batch = threads_batch if threads_batch is not None else threads
        self._n_batch = n_batch
        self._temperature = temperature
        self._max_tokens_cap = max_tokens_cap
        self._glossary = tuple(glossary)
        self._glossary_hash = glossary_digest(self._glossary)
        self._lang_labels: dict[str, str] = (
            dict(lang_labels) if lang_labels is not None else dict(HYMT_LANG_LABELS)
        )
        self._offload: MtOffload = offload
        self._n_gpu_layers = n_gpu_layers
        self._active_gpu_layers = 0
        self._llm: Any = None

    @property
    def glossary(self) -> tuple[str, ...]:
        return self._glossary

    @property
    def glossary_hash(self) -> str:
        return self._glossary_hash

    @property
    def active_device(self) -> str:
        return "gpu" if self._active_gpu_layers != 0 else "cpu"

    @property
    def active_provider(self) -> str:
        return self.active_device

    @property
    def active_gpu_layers(self) -> int:
        return self._active_gpu_layers

    @property
    def model_version(self) -> str:
        """モデルファイル名＋デコード設定＋用語ヒント識別子。"""
        decoding = "greedy" if self._temperature <= 0 else f"t{self._temperature:g}"
        base = f"{self._gguf_path.name}@{decoding}"
        if self._glossary_hash:
            return f"{base}#g{self._glossary_hash}"
        return base

    def _warmup_lang(self) -> str:
        if "en" in self._lang_labels:
            return "en"
        return next(iter(self._lang_labels))

    def _check_chat_template(self, llm: Any) -> None:
        # チャットテンプレートがGGUFに無いと llama.cpp が別形式に暗黙フォールバックし
        # 出力が壊れる。公式GGUFには埋め込み済み — 無ければ入手元を疑う
        if "tokenizer.chat_template" not in (llm.metadata or {}):
            raise TranslationModelError(
                f"翻訳モデルの形式が不正です: models\n{TRANSLATION_GUIDANCE}"
            )

    def _load_llama(self, llama_cls: Any, *, gpu_layers: int) -> Any:
        return llama_cls(
            model_path=str(self._gguf_path),
            n_ctx=CONTEXT_TOKENS,
            n_threads=self._threads,
            n_threads_batch=self._threads_batch,
            n_batch=self._n_batch,
            n_gpu_layers=gpu_layers,
            verbose=False,
        )

    def warmup(self) -> None:
        from llama_cpp import Llama

        if self._llm is not None:
            return  # 冪等: 背後warmupと遅延ロードの二重ロードを防ぐ
        logger.info("翻訳モデルを読み込み中")
        load_cpu_backends()
        warmup_lang = self._warmup_lang()
        gpu_layers = select_llama_gpu_layers(self._offload, self._n_gpu_layers)
        if gpu_layers != 0:
            llm: Any = None
            try:
                llm = self._load_llama(Llama, gpu_layers=gpu_layers)
                self._check_chat_template(llm)
                self._llm = llm
                self._active_gpu_layers = gpu_layers
                self.translate("こんにちは。", warmup_lang)  # ダミー推論（初回遅延対策）
                logger.info("翻訳モデルの準備完了")
                return
            except TranslationModelError:
                self._llm = None
                self._active_gpu_layers = 0
                if llm is not None and hasattr(llm, "close"):
                    llm.close()
                raise
            except Exception as exc:
                logger.warning(
                    "翻訳モデルの GPU オフロード初期化（層数=%d）に失敗したため CPU にフォールバックします: %s",
                    gpu_layers,
                    exc,
                )
                self._llm = None
                self._active_gpu_layers = 0
                if llm is not None and hasattr(llm, "close"):
                    llm.close()
        try:
            llm = self._load_llama(Llama, gpu_layers=0)
        except ValueError as exc:
            if not str(exc).startswith("Failed to load model from file:"):
                raise
            raise TranslationModelError(
                f"翻訳モデルの形式が不正です: models\n{TRANSLATION_GUIDANCE}"
            ) from None
        self._check_chat_template(llm)
        self._llm = llm
        self._active_gpu_layers = 0
        self.translate("こんにちは。", warmup_lang)  # ダミー推論（初回遅延対策）
        logger.info("翻訳モデルの準備完了")

    def _count_input_tokens(self, text_ja: str) -> int:
        """原文のトークン数。プロンプトの定型部分は毎回同じなので数えない。"""
        try:
            return len(self._llm.tokenize(text_ja.encode("utf-8"), add_bos=False, special=False))
        except Exception:  # トークナイザAPIの差異で落ちても翻訳自体は続ける
            logger.debug("トークン数の取得に失敗。文字数で代用します", exc_info=True)
            return len(text_ja)

    def _fits(self, prompt: str, budget: int) -> bool:
        return len(prompt.encode("utf-8")) <= budget or self._count_input_tokens(prompt) <= budget

    def _shorten_prompt(self, text: str, label: str, context: tuple[str, ...], budget: int) -> str:
        original_count = len(context)
        glossary = tuple(
            entry for entry in self._glossary
            if re.split(r"[:：=\t ]", entry, maxsplit=1)[0] in text
        )
        while True:
            prompt = build_prompt(text, label, context=context, glossary=glossary)
            if self._fits(prompt, budget) or not (context or glossary):
                logger.warning(
                    "翻訳の入力上限に合わせて用語ヒント%d件と過去発話%d件を省略しました",
                    len(self._glossary) - len(glossary), original_count - len(context),
                )
                return prompt
            if context:
                context = context[1:]
            else:
                glossary = glossary[:len(glossary) // 2]

    def translate(
        self,
        text_ja: str,
        target_lang: str,
        context: tuple[str, ...] = (),
    ) -> str:
        label = self._lang_labels.get(target_lang)
        if label is None:
            raise ValueError(f"翻訳モデルが未対応の言語: {target_lang}")
        if self._llm is None:  # 通常は起動時 warmup 済み。直接利用時の保険
            self.warmup()
        if (
            target_lang in ("zh", "zh-tw")
            and text_ja.startswith(("空欄", "設問"))
            and label == HYMT_LANG_LABELS[target_lang]
        ):
            answers = _chinese_answer_list(text_ja, traditional=target_lang == "zh-tw")
            if answers is not None:
                return answers
        output = max_tokens_for(self._count_input_tokens(text_ja), self._max_tokens_cap)
        prompt = build_prompt(text_ja, label, context=context, glossary=self._glossary)
        budget = CONTEXT_TOKENS - CHAT_TEMPLATE_TOKENS - output
        # UTF-8は1文字あたり最大4バイト。上限を超え得る入力だけ実際の長さを求める。
        if 4 * len(prompt) > budget and not self._fits(prompt, budget):
            prompt = self._shorten_prompt(text_ja, label, context, budget)
        response = self._llm.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            temperature=self._temperature,
            top_p=TOP_P,
            top_k=TOP_K,
            repeat_penalty=REPEAT_PENALTY,
            max_tokens=output,
        )
        return str(response["choices"][0]["message"]["content"]).strip()

    def supported_languages(self) -> list[str]:
        return list(self._lang_labels)
