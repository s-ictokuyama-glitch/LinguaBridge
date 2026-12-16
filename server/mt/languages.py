"""設定ベースの多言語レジストリ（Hy-MT2 対応言語とカスタム言語名解決）。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

# 既定の 2 言語（config.yaml の既定値と一致）
DEFAULT_LANGUAGE_CODES: tuple[str, ...] = ("en", "zh")

# config の言語コード → プロンプトに書く英語言語名（Hy-MT2 公式対応言語）
HYMT_LANG_LABELS: dict[str, str] = {
    "en": "English",
    "zh": "Simplified Chinese",
    "zh-tw": "Traditional Chinese",
    "ko": "Korean",
    "vi": "Vietnamese",
    "es": "Spanish",
    "pt": "Portuguese",
    "fr": "French",
    "de": "German",
    "id": "Indonesian",
    "th": "Thai",
    "fil": "Filipino",
    "my": "Burmese",
    "ne": "Nepali",
    "ru": "Russian",
    "ar": "Arabic",
    "hi": "Hindi",
    "it": "Italian",
    "tr": "Turkish",
    "uk": "Ukrainian",
}


class LanguageEntry(Protocol):
    @property
    def code(self) -> str: ...

    @property
    def prompt_name(self) -> str | None: ...


def resolve_hymt_lang_labels(languages: Sequence[LanguageEntry]) -> dict[str, str]:
    """設定の languages を Hy-MT2 用 `{code: prompt_name}` へ解決し、未対応言語を拒否する。"""
    resolved: dict[str, str] = {}
    missing: list[str] = []
    for lang in languages:
        override = (lang.prompt_name or "").strip()
        label = override or HYMT_LANG_LABELS.get(lang.code)
        if not label:
            missing.append(lang.code)
            continue
        resolved[lang.code] = label
    if missing:
        raise ValueError(f"翻訳モデルが未対応の言語が languages にある: {sorted(missing)}")
    return resolved
