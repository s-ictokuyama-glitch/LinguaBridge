"""翻訳プロンプトへ固定接頭辞として渡す教科用語ヒントの読み込み。"""

from __future__ import annotations

import hashlib
from pathlib import Path


def load_glossary(path: Path | None) -> tuple[str, ...]:
    """UTF-8 の用語ヒントファイルから空行・コメント行を除いた項目列を返す。"""
    if path is None:
        return ()
    text = path.read_text(encoding="utf-8")
    entries: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        entries.append(line)
    return tuple(entries)


def glossary_digest(entries: tuple[str, ...]) -> str:
    """用語ヒントの内容に対応する短い SHA-256 識別子。空なら空文字列。"""
    if not entries:
        return ""
    payload = "\n".join(entries).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]
