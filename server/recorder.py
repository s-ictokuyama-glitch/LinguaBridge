"""授業記録の保存（イシュー#18 / F-10）。

先生トグルがONの間に確定した発話を蓄積し、セッション終了時にローカルへ書き出す。
機械可読な JSONL（発話ごとの原文・全訳文・タイムスタンプ・計測値）と、
閲覧用の Markdown（日本語＋言語別）を出力する。

プライバシー: 記録対象は先生の発話と訳文のみ。生徒に関する情報（接続元・
言語選択等の個人に紐づく情報）は一切含めない（Utterance のフィールドのみ直列化）。
クラウド送信は行わない（ローカルのファイル書き出しのみ）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from server.recording_files import RecordingFiles

if TYPE_CHECKING:
    from server.caption_history import Utterance


class SessionRecorder:
    """セッション中の発話を蓄積し、終了時にファイル出力する。

    session.history は再送用に直近K件へ丸められるため、記録はここで
    独立に全件を保持する（長い授業でも欠落しない）。

    記録する訳文は「その授業で実際に配信された言語」（アクティブ言語）。
    plan.md §6.3「アクティブ言語のみ翻訳」の方針に従い、記録ON中に接続していた
    生徒が誰も選ばなかった言語は翻訳されないため記録にも含まれない
    （全設定言語を無条件に翻訳すると N-01 の遅延予算を圧迫するため、この設計とする）。
    """

    def __init__(self, out_dir: Path, languages: list[str]) -> None:
        self._out_dir = out_dir
        self._languages = languages
        self._utterances: list[Utterance] = []
        self._written = False
        self._session_dir: Path | None = None
        self._files = RecordingFiles()

    def add(self, utterance: Utterance) -> None:
        """記録ON中に確定した発話を蓄積する（訳文は後から同じオブジェクトに入る）。"""
        self._utterances.append(utterance)

    @property
    def has_entries(self) -> bool:
        return bool(self._utterances)

    def _entry(self, utt: Utterance) -> dict:
        # 生徒情報は一切含めない。Utterance の内容のみ
        return {
            "seq": utt.seq,
            "created_at": utt.created_at.isoformat(),
            "t_start": round(utt.t_start, 2),
            "t_end": round(utt.t_end, 2),
            "ja": utt.text_ja,
            "asr_ms": utt.asr_ms,
            "translations": {
                lang: {"text": tr.text, "engine": tr.engine, "mt_ms": tr.mt_ms}
                for lang, tr in sorted(utt.translations.items())
            },
        }

    def write(self, *, final: bool = True) -> Path | None:
        """蓄積した発話を書き出す。空なら None（何も書かない）。

        フォルダ名は最初の記録発話の時刻（＝実際に授業内容が始まった時刻・ローカル）。
        サーバー起動時刻ではなく授業時刻になり、エントリの created_at とも一致する。
        final=False は暫定保存。同じ保存先へ遅着の発話・訳文を追記できる。
        """
        if self._written or not self._utterances:
            return None
        if self._session_dir is None:
            self._out_dir.mkdir(parents=True, exist_ok=True)
            name = self._utterances[0].created_at.strftime("%Y-%m-%d_%H%M")
            session_dir = self._out_dir / name
            suffix = 1
            while True:
                try:
                    session_dir.mkdir(exist_ok=False)
                except FileExistsError:
                    session_dir = self._out_dir / f"{name}_{suffix}"
                    suffix += 1
                else:
                    self._session_dir = session_dir
                    break
        session_dir = self._session_dir

        languages = [
            lang for lang in self._languages if any(lang in u.translations for u in self._utterances)
        ]
        names = ["transcript.jsonl", "transcript.ja.md", *(f"transcript.{lang}.md" for lang in languages)]
        with self._files.stage(session_dir, names) as files:
            with files["transcript.jsonl"].open("w", encoding="utf-8") as f:
                for utt in self._utterances:
                    f.write(json.dumps(self._entry(utt), ensure_ascii=False) + "\n")
            self._write_markdown(
                files["transcript.ja.md"], "日本語（原文）", lambda u: u.text_ja
            )
            for lang in languages:
                self._write_markdown(
                    files[f"transcript.{lang}.md"],
                    lang,
                    lambda u, lang=lang: (
                        u.translations[lang].text if lang in u.translations else None
                    ),
                )
        self._written = final
        return session_dir

    def _write_markdown(self, path: Path, title: str, getter) -> None:
        lines = [f"# 授業記録（{title}）", ""]
        for utt in self._utterances:
            text = getter(utt)
            if not text:
                continue
            ts = utt.created_at.strftime("%H:%M:%S")
            lines.append(f"- **{ts}** {text}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
