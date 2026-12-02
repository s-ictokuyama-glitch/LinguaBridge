"""授業記録の書き出し（server/recorder.py）のユニットテスト（#18）。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from server.caption_history import Translation, Utterance
from server.recorder import SessionRecorder

STARTED = datetime(2026, 9, 1, 10, 30, tzinfo=timezone.utc)

# JSONL エントリで許可されるキー（生徒情報が混入しないことの厳密チェック）
ALLOWED_ENTRY_KEYS = {"seq", "created_at", "t_start", "t_end", "ja", "asr_ms", "translations"}
ALLOWED_TR_KEYS = {"text", "engine", "mt_ms"}


def make_utterance(seq: int, ja: str, langs: dict[str, str]) -> Utterance:
    # created_at は固定（フォルダ名＝最初の発話時刻の決定性のため）
    utt = Utterance(
        seq=seq, t_start=float(seq), t_end=seq + 1.0, text_ja=ja, asr_ms=10, created_at=STARTED
    )
    for lang, text in langs.items():
        utt.translations[lang] = Translation(lang=lang, text=text, engine="fake", mt_ms=5)
    return utt


def test_empty_recorder_writes_nothing(tmp_path):
    rec = SessionRecorder(tmp_path, ["en", "zh"])
    assert not rec.has_entries
    assert rec.write() is None
    assert list(tmp_path.iterdir()) == []


def test_writes_jsonl_and_per_language_markdown(tmp_path):
    rec = SessionRecorder(tmp_path, ["en", "zh"])
    rec.add(make_utterance(1, "おはよう。", {"en": "[en] おはよう。", "zh": "[zh] おはよう。"}))
    rec.add(make_utterance(2, "光合成の話。", {"en": "[en] 光合成の話。"}))  # zhは無し

    out = rec.write()
    assert out is not None
    assert out.name == "2026-09-01_1030"
    assert (out / "transcript.jsonl").exists()
    assert (out / "transcript.ja.md").exists()
    assert (out / "transcript.en.md").exists()
    assert (out / "transcript.zh.md").exists()  # seq1にzh訳があるので生成される

    lines = (out / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    e0 = json.loads(lines[0])
    assert e0["seq"] == 1
    assert e0["ja"] == "おはよう。"
    assert e0["translations"]["en"]["text"] == "[en] おはよう。"
    assert e0["translations"]["en"]["engine"] == "fake"
    datetime.fromisoformat(e0["created_at"])  # ISO 形式であること

    ja_md = (out / "transcript.ja.md").read_text(encoding="utf-8")
    assert "おはよう。" in ja_md and "光合成の話。" in ja_md
    en_md = (out / "transcript.en.md").read_text(encoding="utf-8")
    assert "[en] おはよう。" in en_md and "[en] 光合成の話。" in en_md


def test_language_with_no_translation_gets_no_file(tmp_path):
    rec = SessionRecorder(tmp_path, ["en", "zh"])
    rec.add(make_utterance(1, "英語だけ。", {"en": "[en] 英語だけ。"}))  # zh訳は一度も無い
    out = rec.write()
    assert out is not None
    assert (out / "transcript.en.md").exists()
    assert not (out / "transcript.zh.md").exists()  # zh訳ゼロ → ファイル作らない


def test_no_student_or_connection_info_in_output(tmp_path):
    rec = SessionRecorder(tmp_path, ["en", "zh"])
    rec.add(make_utterance(1, "テスト。", {"en": "[en] テスト。"}))
    out = rec.write()
    assert out is not None
    entry = json.loads((out / "transcript.jsonl").read_text(encoding="utf-8").splitlines()[0])
    # キー集合が発話由来のものだけであること（client/ws/ip等が無い）
    assert set(entry.keys()) == ALLOWED_ENTRY_KEYS
    assert set(entry["translations"]["en"].keys()) == ALLOWED_TR_KEYS


def test_write_is_idempotent(tmp_path):
    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "一度きり。", {"en": "[en] 一度きり。"}))
    assert rec.write() is not None
    assert rec.write() is None  # 二度目は書かない


def test_provisional_write_keeps_late_entries_and_translations_in_same_directory(tmp_path):
    rec = SessionRecorder(tmp_path, ["en"])
    first = make_utterance(1, "先に確定。", {})
    rec.add(first)
    directory = rec.write(final=False)
    assert directory is not None
    assert not (directory / "transcript.en.md").exists()
    first.translations["en"] = Translation(lang="en", text="First.", engine="fake", mt_ms=5)
    rec.add(make_utterance(2, "遅れて確定。", {"en": "Late."}))
    assert rec.write() == directory
    entries = [json.loads(line) for line in (directory / "transcript.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [entry["ja"] for entry in entries] == ["先に確定。", "遅れて確定。"]
    assert [entry["translations"]["en"]["text"] for entry in entries] == ["First.", "Late."]
    assert list(tmp_path.iterdir()) == [directory]
    before = recording_files(directory)
    assert rec.write() is None
    assert rec.write(final=False) is None
    assert recording_files(directory) == before


def test_uncapped_beyond_history_limit(tmp_path):
    # session.history は50件で丸められるが、recorderは全件保持する
    rec = SessionRecorder(tmp_path, ["en"])
    for i in range(1, 61):
        rec.add(make_utterance(i, f"発話{i}", {"en": f"[en] 発話{i}"}))
    out = rec.write()
    assert out is not None
    lines = (out / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 60


def recording_files(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def assert_recorded_utterance(directory: Path, utterance: Utterance) -> None:
    entries = [
        json.loads(line)
        for line in (directory / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(entries) == 1
    assert entries[0]["ja"] == utterance.text_ja
    assert entries[0]["translations"] == {
        lang: {"text": tr.text, "engine": tr.engine, "mt_ms": tr.mt_ms}
        for lang, tr in utterance.translations.items()
    }
    texts = {"ja": utterance.text_ja}
    texts.update({lang: tr.text for lang, tr in utterance.translations.items()})
    assert set(recording_files(directory)) == {
        "transcript.jsonl", *(f"transcript.{lang}.md" for lang in texts)
    }
    for lang, text in texts.items():
        lines = (directory / f"transcript.{lang}.md").read_text(encoding="utf-8").splitlines()
        assert lines[2:] == [f"- **{utterance.created_at:%H:%M:%S}** {text}"]


def open_with_partial_jsonl(path, *args, **kwargs):
    stream = open(path, *args, **kwargs)
    if path.name.endswith("transcript.jsonl") and args[:1] == ("w",):
        with stream:
            stream.write("partial JSONL")
        raise OSError("injected JSONL failure")
    return stream


def test_failed_rewrite_preserves_provisional_jsonl(tmp_path, monkeypatch):
    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "保存済み。", {}))
    path = rec.write(final=False) / "transcript.jsonl"
    before = path.read_bytes()
    rec.add(make_utterance(2, "遅れて確定。", {}))
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", open_with_partial_jsonl)
        with pytest.raises(OSError, match="injected JSONL failure"):
            rec.write()
    assert path.read_bytes() == before


def restrict_recording_file(path: Path, *, extra_reader: bool = False) -> None:
    if os.name == "nt":
        grants = ["*S-1-3-4:(F)"]  # OWNER RIGHTS
        if extra_reader:
            grants.append("*S-1-5-18:(R)")  # Local System
        subprocess.run(["icacls", path, "/inheritance:r", "/grant:r", *grants],
                       check=True, capture_output=True)
    else:
        path.chmod(0o640 if extra_reader else 0o600)


def file_access(path: Path):
    if os.name == "nt":
        listing = subprocess.check_output(["icacls", path.name], cwd=path.parent)
        return [line.strip() for line in listing.removeprefix(os.fsencode(path.name)).splitlines()]
    info = path.stat()
    return stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid


def test_final_recording_preserves_individual_file_permissions(tmp_path):
    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "保存済み。", {}))
    path = rec.write(final=False) / "transcript.jsonl"
    restrict_recording_file(path)
    before = file_access(path)
    rec.add(make_utterance(2, "遅れて確定。", {}))
    rec.write()
    assert [json.loads(line)["seq"] for line in path.read_text(encoding="utf-8").splitlines()] == [1, 2]
    assert file_access(path) == before


@pytest.mark.parametrize("failed_file", ["transcript.jsonl", "transcript.en.md"])
def test_partial_write_keeps_file_access_and_last_complete_recording(tmp_path, monkeypatch, failed_file):
    rec = SessionRecorder(tmp_path, ["en", "zh"])
    rec.add(make_utterance(1, "一。", {"en": "First."}))
    directory = rec.write(final=False)
    for path in directory.iterdir():
        restrict_recording_file(path, extra_reader=(path.suffix == ".md"))
    previous = recording_files(directory)
    access = {name: file_access(directory / name) for name in previous}
    rec.add(make_utterance(2, "二。", {"en": "Second.", "zh": "第二。"}))
    ordinary_open = Path.open
    observed = []

    def fail_while_writing(path, mode="r", *args, **kwargs):
        stream = ordinary_open(path, mode, *args, **kwargs)
        if path.name.endswith(failed_file) and mode == "w":
            with stream:
                observed.append(file_access(path))
                stream.write("partial")
                stream.flush()
                observed.append(file_access(path))
            raise OSError("injected partial write")
        return stream

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_while_writing)
        with pytest.raises(OSError, match="injected partial write"):
            rec.write()
    assert observed == [access[failed_file], access[failed_file]]
    assert recording_files(directory) == previous
    assert {name: file_access(directory / name) for name in previous} == access

    assert rec.write() == directory
    rows = (directory / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["seq"] for line in rows] == [1, 2]
    new_translation = directory / "transcript.zh.md"
    assert new_translation.read_text(encoding="utf-8").endswith("第二。\n")
    ordinary_file = directory / "default-access"
    ordinary_file.touch()
    assert file_access(new_translation) == file_access(ordinary_file)
    assert {name: file_access(directory / name) for name in previous} == access


def test_read_only_translation_keeps_provisional_recording_and_allows_retry(tmp_path):
    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "一。", {"en": "First."}))
    directory = rec.write(final=False)
    previous = recording_files(directory)
    rec.add(make_utterance(2, "二。", {"en": "Second."}))
    translation = directory / "transcript.en.md"
    mode = stat.S_IMODE(translation.stat().st_mode)
    translation.chmod(stat.S_IREAD)
    try:
        if os.name != "nt" and os.access(translation, os.W_OK):
            pytest.skip("実行ユーザーは読み取り専用ファイルにも書き込める")
        with pytest.raises(PermissionError):
            rec.write()
        assert recording_files(directory) == previous
    finally:
        translation.chmod(mode)
    assert rec.write() == directory
    assert translation.read_text(encoding="utf-8").endswith("Second.\n")


def test_late_publication_failure_rolls_back_published_files(tmp_path, monkeypatch):
    from server import recording_files as recording_io

    rec = SessionRecorder(tmp_path, ["zh", "en"])
    rec.add(make_utterance(1, "一。", {"en": "First."}))
    directory = rec.write(final=False)
    previous = recording_files(directory)
    rec.add(make_utterance(2, "二。", {"en": "Second.", "zh": "第二。"}))
    publish = recording_io.replace_existing

    def fail_last(stage, destination):
        if destination.name == "transcript.en.md":
            raise OSError("injected late publication failure")
        publish(stage, destination)

    with monkeypatch.context() as patch:
        patch.setattr(recording_io, "replace_existing", fail_last)
        with pytest.raises(OSError, match="injected late publication failure"):
            rec.write()
    assert recording_files(directory) == previous
    assert rec.write() == directory
    assert (directory / "transcript.zh.md").read_text(encoding="utf-8").endswith("第二。\n")


def test_retry_after_failed_restore_uses_last_complete_recording_access(tmp_path, monkeypatch):
    from server import recording_files as recording_io

    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "一。", {"en": "First."}))
    directory = rec.write(final=False)
    target = directory / "transcript.jsonl"
    restrict_recording_file(target)
    previous, permissions = target.read_bytes(), file_access(target)
    rec.add(make_utterance(2, "二。", {"en": "Second."}))

    def fail_publication(stage, destination):
        # ReplaceFileW の ERROR_UNABLE_TO_MOVE_REPLACEMENT では旧公開名が消える場合がある。
        destination.unlink()
        raise OSError("injected publication failure")

    original_replace = Path.replace

    def fail_restore(path, destination):
        if destination == target:
            raise PermissionError("injected restore failure")
        return original_replace(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(recording_io, "replace_existing", fail_publication)
        patch.setattr(Path, "replace", fail_restore)
        with pytest.raises(OSError, match="injected publication failure"):
            rec.write()
    assert any(p.read_bytes() == previous and file_access(p) == permissions
               for p in tmp_path.rglob("transcript.jsonl"))
    assert rec.write() == directory
    assert file_access(target) == permissions
    assert [json.loads(line)["seq"] for line in target.read_text(encoding="utf-8").splitlines()] == [1, 2]
    assert set(directory.iterdir()) == {target, directory / "transcript.ja.md", directory / "transcript.en.md"}


@pytest.mark.parametrize("failure_stage", ["mkdir", "jsonl", "markdown"])
def test_write_retries_after_io_failure_without_mixing_sessions(tmp_path, monkeypatch, failure_stage):
    output_root = tmp_path / "recordings"
    rec = SessionRecorder(output_root, ["en", "zh"])
    first = make_utterance(1, "最初の授業。", {"en": "First lesson.", "zh": "第一堂课。"})
    rec.add(first)
    original_write_text = Path.write_text

    def fail_mkdir(path, *args, **kwargs):
        raise OSError("injected mkdir failure")

    def fail_markdown(path, *args, **kwargs):
        if path.name.endswith("transcript.zh.md"):
            original_write_text(path, "partial Markdown", encoding="utf-8")
            raise OSError("injected Markdown failure")
        return original_write_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if failure_stage == "mkdir":
            patch.setattr(Path, "mkdir", fail_mkdir)
        elif failure_stage == "jsonl":
            patch.setattr(Path, "open", open_with_partial_jsonl)
        else:
            patch.setattr(Path, "write_text", fail_markdown)
        with pytest.raises(OSError, match="injected"):
            rec.write()

    other = SessionRecorder(output_root, ["en", "zh"])
    second = make_utterance(1, "次の授業。", {"en": "Second lesson.", "zh": "第二堂课。"})
    other.add(second)
    other_directory = other.write()
    assert other_directory is not None
    other_files = recording_files(other_directory)

    directory = rec.write()
    assert directory is not None
    assert directory != other_directory
    assert_recorded_utterance(directory, first)
    assert_recorded_utterance(other_directory, second)
    assert recording_files(other_directory) == other_files
    saved_files = recording_files(directory)
    assert rec.write() is None
    assert recording_files(directory) == saved_files
    assert set(output_root.iterdir()) == {directory, other_directory}


def test_same_minute_sessions_preserve_all_language_files(tmp_path):
    directories = []
    snapshots = []
    for number in range(3):
        rec = SessionRecorder(tmp_path, ["en", "zh"])
        utterance = make_utterance(
            1, f"授業{number}。", {"en": f"Lesson {number}.", "zh": f"第{number}堂课。"}
        )
        rec.add(utterance)
        directory = rec.write()
        assert directory is not None
        expected_name = "2026-09-01_1030" + (f"_{number}" if number else "")
        assert directory.name == expected_name
        assert_recorded_utterance(directory, utterance)
        directories.append(directory)
        snapshots.append(recording_files(directory))
        for previous, saved_files in zip(directories, snapshots):
            assert recording_files(previous) == saved_files
    assert set(tmp_path.iterdir()) == set(directories)
