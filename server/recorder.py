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
import logging
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from server.recording_files import RecordingFiles

if TYPE_CHECKING:
    from server.caption_history import Utterance

logger = logging.getLogger(__name__)


def _merge_entry(previous: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any]:
    if previous is None:
        return current
    merged = dict(previous.get("translations") or {})
    merged.update(current.get("translations") or {})
    return {**current, "translations": dict(sorted(merged.items()))}


def load_jsonl_entries(path: Path) -> list[dict[str, Any]]:
    """逐次追記された JSONL を読み込み、seq ごとに最新の1件へ統合する。

    クラッシュ等で末尾行が UTF-8 マルチバイト文字の途中で切れていても、
    直前までの有効な JSON 行を seq 順で復元する。
    """
    by_seq: dict[int, dict[str, Any]] = {}
    for raw_bytes in path.read_bytes().splitlines():
        raw_bytes = raw_bytes.strip()
        if not raw_bytes:
            continue
        try:
            entry = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        seq = entry.get("seq") if isinstance(entry, dict) else None
        if isinstance(seq, bool) or not isinstance(seq, int):
            continue
        by_seq[seq] = _merge_entry(by_seq.get(seq), entry)
    return [by_seq[seq] for seq in sorted(by_seq)]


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
        self._recorded_seqs: set[int] = set()
        self._written = False
        self._session_dir: Path | None = None
        self._files = RecordingFiles()
        self._pending_lines: deque[bytes] = deque()
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()

    def add(self, utterance: Utterance) -> None:
        """記録ON中に確定した発話を蓄積する（訳文は後から同じオブジェクトに入る）。"""
        with self._lock:
            self._utterances.append(utterance)
            self._recorded_seqs.add(utterance.seq)

    def is_recorded(self, seq: int) -> bool:
        with self._lock:
            return seq in self._recorded_seqs

    @property
    def has_entries(self) -> bool:
        with self._lock:
            return bool(self._utterances)

    def _entry(self, utt: Utterance) -> dict[str, Any]:
        # 生徒情報は一切含めない。Utterance の内容のみ
        translations = utt.translations.copy()
        return {
            "seq": utt.seq,
            "created_at": utt.created_at.isoformat(),
            "t_start": round(utt.t_start, 2),
            "t_end": round(utt.t_end, 2),
            "ja": utt.text_ja,
            "asr_ms": utt.asr_ms,
            "translations": {
                lang: {"text": tr.text, "engine": tr.engine, "mt_ms": tr.mt_ms}
                for lang, tr in sorted(translations.items())
            },
        }

    def snapshot_entry(self, utt: Utterance) -> dict[str, Any]:
        """イベントループ側で翻訳辞書の競合を避けるための不変スナップショットを作る。"""
        return self._entry(utt)

    def _ensure_session_dir(self, first_created_at: datetime) -> Path:
        if self._session_dir is None:
            self._out_dir.mkdir(parents=True, exist_ok=True)
            name = first_created_at.strftime("%Y-%m-%d_%H%M")
            session_dir = self._out_dir / name
            suffix = 1
            while True:
                try:
                    session_dir.mkdir(exist_ok=False)
                except FileExistsError:
                    session_dir = self._out_dir / f"{name}_{suffix}"
                    suffix += 1
                else:
                    self._files.bind(session_dir)
                    self._session_dir = session_dir
                    break
        else:
            self._files.recover(self._session_dir)
        return self._session_dir

    def _append_entry(self, entry: dict[str, Any]) -> Path | None:
        with self._io_lock:
            with self._lock:
                first_created_at = self._utterances[0].created_at if self._utterances else None
            if self._written or first_created_at is None:
                return None
            # 保存先の準備や追記に失敗した行は、次の追記時に古い順で書き直す。
            self._pending_lines.append(json.dumps(entry, ensure_ascii=False).encode("utf-8"))
            session_dir = self._ensure_session_dir(first_created_at)
            jsonl_path = session_dir / "transcript.jsonl"
            while self._pending_lines:
                self._files.append_line(jsonl_path, self._pending_lines[0])
                self._pending_lines.popleft()
            return jsonl_path

    def append_utterance(
        self, utterance: Utterance, entry: dict[str, Any] | None = None
    ) -> Path | None:
        """確定した発話を transcript.jsonl へ逐次追記しフラッシュする。"""
        with self._lock:
            if utterance.seq not in self._recorded_seqs:
                self._utterances.append(utterance)
                self._recorded_seqs.add(utterance.seq)
        payload = entry if entry is not None else self._entry(utterance)
        return self._append_entry(payload)

    def append_translation(
        self, utterance: Utterance, lang: str, entry: dict[str, Any] | None = None
    ) -> Path | None:
        """記録対象の発話に訳文が確定したとき、最新の訳文入りエントリを追記する。"""
        with self._lock:
            if utterance.seq not in self._recorded_seqs:
                return None
        if entry is None and lang not in utterance.translations:
            return None
        payload = entry if entry is not None else self._entry(utterance)
        return self._append_entry(payload)

    def _compact_entries(
        self, session_dir: Path, utterances: list[Utterance]
    ) -> list[dict[str, Any]]:
        by_seq: dict[int, dict[str, Any]] = {}
        jsonl_path = session_dir / "transcript.jsonl"
        if self._files.has_file(jsonl_path):
            try:
                for entry in load_jsonl_entries(jsonl_path):
                    by_seq[entry["seq"]] = entry
            except OSError:
                logger.warning(
                    "追記済み JSONL の読み込みに失敗したためメモリ上の発話から生成します: %s",
                    jsonl_path,
                )
        for line in self._pending_lines:
            entry = json.loads(line)
            by_seq[entry["seq"]] = _merge_entry(by_seq.get(entry["seq"]), entry)
        for utt in utterances:
            by_seq[utt.seq] = _merge_entry(by_seq.get(utt.seq), self._entry(utt))
        return [by_seq[seq] for seq in sorted(by_seq)]

    def seal(self) -> None:
        """最後の書き出し中に追記がなかったことを確認したら、以後の変更を止める。"""
        with self._lock:
            self._written = True

    def write(self, *, final: bool = True) -> Path | None:
        """蓄積した発話を書き出す。空なら None（何も書かない）。

        フォルダ名は最初の記録発話の時刻（＝実際に授業内容が始まった時刻・ローカル）。
        サーバー起動時刻ではなく授業時刻になり、エントリの created_at とも一致する。
        final=False は暫定保存。同じ保存先へ遅着の発話・訳文を追記できる。
        """
        with self._io_lock:
            return self._write_locked(final=final)

    def _write_locked(self, *, final: bool) -> Path | None:
        with self._lock:
            utterances = list(self._utterances)
        if self._written or not utterances:
            return None
        session_dir = self._ensure_session_dir(utterances[0].created_at)

        entries = self._compact_entries(session_dir, utterances)
        present = {lang for entry in entries for lang in entry["translations"]}
        languages = [lang for lang in self._languages if lang in present]
        for lang in sorted(present - set(languages)):
            languages.append(lang)
        names = [
            "transcript.jsonl",
            "transcript.ja.md",
            *(f"transcript.{lang}.md" for lang in languages),
        ]
        with self._files.stage(session_dir, names) as files:
            with files["transcript.jsonl"].open("w", encoding="utf-8") as f:
                for entry in entries:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self._write_markdown(
                files["transcript.ja.md"], "日本語（原文）", entries, lambda e: e["ja"]
            )
            for lang in languages:
                self._write_markdown(
                    files[f"transcript.{lang}.md"],
                    lang,
                    entries,
                    lambda e, lang=lang: (
                        e["translations"][lang]["text"]
                        if lang in e["translations"]
                        else None
                    ),
                )
        self._pending_lines.clear()
        if final:
            self.seal()
        return session_dir

    def _write_markdown(self, path: Path, title: str, entries: list[dict[str, Any]], getter) -> None:
        lines = [f"# 授業記録（{title}）", ""]
        for entry in entries:
            text = getter(entry)
            if not text:
                continue
            ts = datetime.fromisoformat(entry["created_at"]).strftime("%H:%M:%S")
            lines.append(f"- **{ts}** {text}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
