"""記録 OFF・ON・OFF の3発話について、受信・表示・保存を照合する。"""
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import time


def _check_delivery(frames: list[dict], snapshot: dict, entry: dict, count: int) -> None:
    received = [(f["role"], f["message"]) for f in frames if f["direction"] == "received" and "message" in f]
    for role, message in received:
        if message["type"] == "error":
            raise RuntimeError(f"{role} が配信エラーを受信しました: {message['code']}")
    finals = [msg for role, msg in received if role == "teacher" and msg["type"] == "asr_final"]
    assert [m["seq"] for m in finals] == list(range(1, count + 1)), finals
    assert snapshot["teacher"] == [f"#{m['seq']} {m['ja']}" for m in finals]
    assert entry["seq"] == 2 and entry["ja"] == finals[1]["ja"] and entry["asr_ms"] == finals[1]["asr_ms"]
    for lang in ("en", "zh"):
        captions = [msg for role, msg in received if role == lang and msg["type"] == "caption"]
        for final, caption, card in zip(finals, captions, snapshot[lang], strict=True):
            assert caption["lang"] == lang and not caption.get("untranslated"), caption
            assert caption["seq"] == final["seq"] and caption["ja"] == final["ja"], caption
            assert caption["text"].strip() and not caption["text"].startswith(f"[{lang}]"), caption
            assert card == {key: caption[key] for key in ("seq", "ja", "text")}, card
        translation = entry["translations"][lang]
        assert translation["engine"] == "hy-mt2" and translation["text"] == captions[1]["text"], translation
        assert entry["created_at"] == captions[1]["created_at"]


@dataclass(frozen=True)
class LiveRecording:
    path: Path
    raw: bytes
    entry: dict

    def check_unchanged(self, data: Path) -> None:
        assert list(data.rglob("transcript*")) == [self.path] and self.path.read_bytes() == self.raw, (
            "記録 OFF の3番目の発話で保存内容が変化しました"
        )

    def check_final(self, data: Path, frames: list[dict], snapshot: dict) -> dict:
        texts = {"ja": self.entry["ja"], **{lang: tr["text"] for lang, tr in self.entry["translations"].items()}}
        markdown = {lang: self.path.with_name(f"transcript.{lang}.md") for lang in texts}
        expected = {self.path, *markdown.values()}
        deadline = time.monotonic() + 5
        while set(data.rglob("transcript*")) != expected:
            if time.monotonic() >= deadline:
                raise TimeoutError("終了後の JSONL と日本語・英語・中国語の Markdown が揃いません")
            time.sleep(0.05)
        entries = [json.loads(line) for line in self.path.read_bytes().splitlines()]
        assert entries == [self.entry], entries
        _check_delivery(frames, snapshot, entries[0], 3)
        stamp = datetime.fromisoformat(self.entry["created_at"]).strftime("%H:%M:%S")
        for lang, path in markdown.items():
            lines = path.read_text(encoding="utf-8").splitlines()
            assert [line for line in lines if line.startswith("- ")] == [f"- **{stamp}** {texts[lang]}"], lines
        return entries[0]


def wait_for_live_recording(data: Path, frames: list[dict], snapshot: dict) -> LiveRecording:
    deadline = time.monotonic() + 5
    while True:
        paths = list(data.rglob("transcript*"))
        if paths:
            assert len(paths) == 1 and paths[0].name == "transcript.jsonl", paths
            raw = paths[0].read_bytes()
            if raw.endswith(b"\n") and len(raw.splitlines()) >= 3:
                break
        if time.monotonic() >= deadline:
            raise TimeoutError("記録 ON の発話の原文・英訳・中訳が終了前に逐次追記されませんでした")
        time.sleep(0.05)

    source, update, entry = [json.loads(line) for line in raw.splitlines()]
    assert set(entry) == {"seq", "created_at", "t_start", "t_end", "ja", "asr_ms", "translations"}, entry
    assert set(entry["translations"]) == {"en", "zh"}, entry
    assert source == {**entry, "translations": {}}, source
    first_lang, = update["translations"]
    assert update == {**entry, "translations": {first_lang: entry["translations"][first_lang]}}, update
    _check_delivery(frames, snapshot, entry, 2)
    return LiveRecording(paths[0], raw, entry)
