"""授業記録の書き出し（server/recorder.py）のユニットテスト（#18）。"""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from server.caption_history import Translation, Utterance
from server.recorder import SessionRecorder, load_jsonl_entries
from tests.file_access import file_access, restrict_file as restrict_recording_file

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


def test_live_append_continues_after_provisional_write_until_final_save(tmp_path):
    rec = SessionRecorder(tmp_path, ["en"])
    first = make_utterance(1, "一。", {})
    path = rec.append_utterance(first)
    assert rec.write(final=False) == path.parent
    first.translations["en"] = Translation(lang="en", text="First.", engine="fake", mt_ms=5)
    rec.append_translation(first, "en")
    rec.append_utterance(make_utterance(2, "二。", {}))

    recovered = load_jsonl_entries(path)
    assert [entry["seq"] for entry in recovered] == [1, 2]
    assert recovered[0]["translations"]["en"]["text"] == "First."
    assert rec.write() == path.parent
    assert [json.loads(line) for line in path.read_bytes().splitlines()] == recovered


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


@pytest.mark.parametrize("append_before_retry", [False, True])
def test_retry_after_failed_restore_uses_last_complete_recording_access(
    tmp_path, monkeypatch, append_before_retry,
):
    from server import recording_files as recording_io

    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "一。", {"en": "First."}))
    directory = rec.write(final=False)
    target = directory / "transcript.jsonl"
    restrict_recording_file(target)
    previous, permissions = target.read_bytes(), file_access(target)
    second = make_utterance(2, "二。", {"en": "Second."})
    rec.add(second)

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
    if append_before_retry:
        assert rec.append_utterance(second) == target
        assert [entry["seq"] for entry in load_jsonl_entries(target)] == [1, 2]
        assert file_access(target) == permissions
        assert set(recording_files(directory)) == {"transcript.jsonl", "transcript.ja.md", "transcript.en.md"}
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


@pytest.mark.parametrize("operation", ["append", "provisional", "final"])
@pytest.mark.parametrize("swapped", ["directory", "transcript.jsonl"])
def test_same_path_swap_preserves_other_lesson_and_retries(tmp_path, operation, swapped):
    rec = SessionRecorder(tmp_path / "school", ["en", "zh"])
    path = rec.append_utterance(make_utterance(1, "一。", {"en": "First."}))
    directory = path.parent
    other = SessionRecorder(tmp_path / "other", ["en", "zh"])
    other.add(make_utterance(1, "別の授業。", {"zh": "另一堂课。"}))
    foreign = other.write()
    original = directory if swapped == "directory" else path
    replacement = foreign if swapped == "directory" else foreign / swapped
    offline = original.rename(tmp_path / "offline")
    replacement.rename(original)
    before = recording_files(directory)

    second = make_utterance(2, "二。", {})
    with pytest.raises(OSError):
        if operation == "append":
            rec.append_utterance(second)
        else:
            rec.add(second)
            rec.write(final=operation == "final")
    assert recording_files(directory) == before

    original.rename(replacement)
    offline.rename(original)
    assert rec.write() == directory
    restored = load_jsonl_entries(path)
    assert [entry["ja"] for entry in restored] == ["一。", "二。"]
    assert set(restored[0]["translations"]) == {"en"}
    assert not (directory / "transcript.zh.md").exists()


@pytest.mark.parametrize("name", ["transcript.en.md", "transcript.zh.md"])
def test_foreign_markdown_after_provisional_save_is_preserved(tmp_path, name):
    rec = SessionRecorder(tmp_path, ["en", "zh"])
    rec.add(make_utterance(1, "一。", {"en": "First."}))
    directory = rec.write(final=False)
    target = directory / name
    offline = target.rename(tmp_path / "offline") if target.exists() else None
    target.write_bytes(b"other lesson")
    previous = recording_files(directory)
    rec.add(make_utterance(2, "二。", {"en": "Second.", "zh": "第二。"}))
    with pytest.raises(OSError):
        rec.write()
    assert recording_files(directory) == previous

    target.rename(tmp_path / "other")
    if offline:
        offline.rename(target)
    assert rec.write() == directory
    assert (directory / "transcript.zh.md").read_text(encoding="utf-8").endswith("第二。\n")


def test_same_path_swap_during_staging_preserves_replacement(tmp_path, monkeypatch):
    rec = SessionRecorder(tmp_path, ["en"])
    path = rec.append_utterance(make_utterance(1, "一。", {}))
    offline = tmp_path / "offline"
    markdown = Path.write_text

    def swap_after_write(*args, **kwargs):
        size = markdown(*args, **kwargs)
        path.rename(offline)
        path.write_bytes(b"other lesson")
        return size

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", swap_after_write)
        with pytest.raises(OSError):
            rec.write()
    assert recording_files(path.parent) == {path.name: b"other lesson"}
    path.rename(tmp_path / "other")
    offline.rename(path)
    assert rec.write() == path.parent


@pytest.mark.parametrize("hardlinks", [True, False])
@pytest.mark.parametrize("swapped", ["directory", "target", "backup"])
def test_pending_restore_rejects_swapped_recording(tmp_path, monkeypatch, hardlinks, swapped):
    from server import recording_files as recording_io

    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "一。", {}))
    directory = rec.write(final=False)
    target = directory / "transcript.jsonl"
    rec.add(make_utterance(2, "二。", {}))
    publish = recording_io.replace_existing
    if not hardlinks:
        monkeypatch.setattr(Path, "hardlink_to", unsupported_fs_operation)

    def interrupt_publish(stage, destination):
        publish(stage, destination)
        raise OSError("interrupted publication")

    def interrupt_restore(*args):
        raise OSError("interrupted restore")

    with monkeypatch.context() as patch:
        patch.setattr(recording_io, "replace_existing", interrupt_publish)
        patch.setattr(Path, "replace", interrupt_restore)
        with pytest.raises(OSError, match="interrupted publication"):
            rec.write()
    (backup,) = directory.glob("*/transcript.jsonl")
    original = {"target": target, "backup": backup, "directory": directory}[swapped]
    offline = original.rename(tmp_path / "offline")
    if swapped == "directory":
        shutil.copytree(offline, directory)
    else:
        original.write_bytes(b"other lesson")
    before = {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}
    third = make_utterance(3, "三。", {})
    with pytest.raises(OSError):
        rec.append_utterance(third)
    assert {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()} == before

    original.rename(tmp_path / "other")
    offline.rename(original)
    assert rec.append_utterance(third) == target
    assert [entry["seq"] for entry in load_jsonl_entries(target)] == [1, 3]
    assert rec.write() == directory
    assert [entry["seq"] for entry in load_jsonl_entries(target)] == [1, 2, 3]


def test_same_path_swap_during_restore_copy_preserves_replacement(tmp_path, monkeypatch):
    from server import recording_files as recording_io

    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "一。", {}))
    directory = rec.write(final=False)
    target = directory / "transcript.jsonl"
    offline = tmp_path / "offline"
    rec.add(make_utterance(2, "二。", {}))
    publish, copy = recording_io.replace_existing, shutil.copy2

    def interrupt_publish(stage, destination):
        publish(stage, destination)
        raise OSError("interrupted publication")

    def swap_during_restore(source, destination):
        result = copy(source, destination)
        if source.parent != directory:
            target.rename(offline)
            target.write_bytes(b"other lesson")
        return result

    monkeypatch.setattr(Path, "hardlink_to", unsupported_fs_operation)
    with monkeypatch.context() as patch:
        patch.setattr(recording_io, "replace_existing", interrupt_publish)
        patch.setattr(shutil, "copy2", swap_during_restore)
        with pytest.raises(OSError, match="interrupted publication"):
            rec.write()
    assert target.read_bytes() == b"other lesson"

    target.rename(tmp_path / "other")
    offline.rename(target)
    assert rec.write() == directory
    assert [entry["seq"] for entry in load_jsonl_entries(target)] == [1, 2]


def test_live_append_flushes_incrementally_and_compacts_on_write(tmp_path):
    rec = SessionRecorder(tmp_path, ["en", "zh"])
    u1 = make_utterance(1, "最初の発話。", {})
    rec.add(u1)
    jsonl_path = rec.append_utterance(u1)
    assert jsonl_path is not None and jsonl_path.exists()
    assert not (jsonl_path.parent / "transcript.ja.md").exists()

    # 訳文確定ごとに逐次追記される（未記録の seq は無視される）
    u1.translations["en"] = Translation(lang="en", text="[en] 最初の発話。", engine="fake", mt_ms=4)
    assert rec.append_translation(u1, "en") == jsonl_path
    unrecorded = make_utterance(99, "記録OFFの発話。", {"en": "[en] 記録OFF。"})
    assert rec.append_translation(unrecorded, "en") is None

    u2 = make_utterance(2, "二番目の発話。", {})
    rec.add(u2)
    assert rec.append_utterance(u2) == jsonl_path

    # write() を呼ばずにクラッシュした状態を想定し、ディスク上の JSONL だけで復元できること
    raw_lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == 3
    for line in raw_lines:
        parsed = json.loads(line)
        assert set(parsed.keys()) == ALLOWED_ENTRY_KEYS
        for tr in parsed["translations"].values():
            assert set(tr.keys()) == ALLOWED_TR_KEYS

    # 末尾行がクラッシュで途中切断されていても直前までの有効行を復元できること
    with jsonl_path.open("a", encoding="utf-8") as f:
        f.write('{"seq": 3, "ja": "途中切断')
    recovered = load_jsonl_entries(jsonl_path)
    assert [e["seq"] for e in recovered] == [1, 2]
    assert recovered[0]["translations"]["en"]["text"] == "[en] 最初の発話。"
    assert recovered[1]["translations"] == {}

    # 終了時の write() で同じフォルダへ重複解消済み JSONL と Markdown を出力する
    out = rec.write()
    assert out == jsonl_path.parent
    final_rows = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines()]
    assert [row["seq"] for row in final_rows] == [1, 2]
    assert final_rows[0]["translations"]["en"]["text"] == "[en] 最初の発話。"
    assert (out / "transcript.ja.md").exists()
    assert (out / "transcript.en.md").exists()
    assert not (out / "transcript.zh.md").exists()

    # 確定保存後の遅着 append_translation は確定済みファイルを変更しない
    before = recording_files(out)
    u2.translations["zh"] = Translation(lang="zh", text="[zh] 遅着。", engine="fake", mt_ms=3)
    assert rec.append_translation(u2, "zh") is None
    assert recording_files(out) == before


def _make_unsupported_fs_error() -> OSError:
    if os.name == "nt":
        err = OSError("Incorrect function")
        err.winerror = 1  # ERROR_INVALID_FUNCTION (exFAT / FAT32)
        return err
    return OSError(errno.EOPNOTSUPP, "Operation not supported")


def unsupported_fs_operation(*args, **kwargs):
    raise _make_unsupported_fs_error()


@pytest.mark.parametrize("hardlinks", [True, False])
def test_failed_permission_transfer_never_publishes_with_default_access(tmp_path, monkeypatch, hardlinks):
    from server import recording_files as recording_io

    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "一。", {}))
    directory = rec.write(final=False)
    target = directory / "transcript.jsonl"
    restrict_recording_file(target)
    access = file_access(target)
    previous = recording_files(directory)
    rec.add(make_utterance(2, "二。", {}))
    if not hardlinks:
        monkeypatch.setattr(Path, "hardlink_to", unsupported_fs_operation)
    monkeypatch.setattr(recording_io, "create_protected", unsupported_fs_operation)
    with pytest.raises(OSError):
        rec.write()
    assert recording_files(directory) == previous
    assert file_access(target) == access


def test_backup_and_restore_copies_keep_access_before_writing(tmp_path, monkeypatch):
    from server import recording_files as recording_io

    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "一。", {}))
    directory = rec.write(final=False)
    target = directory / "transcript.jsonl"
    restrict_recording_file(target)
    access = file_access(target)
    previous = recording_files(directory)
    rec.add(make_utterance(2, "二。", {}))
    copy = shutil.copy2
    publish = recording_io.replace_existing
    observed = []

    def observe_copy(source, destination):
        if source.name == target.name:
            observed.append(file_access(destination) if destination.exists() else None)
        return copy(source, destination)

    def fail_after_publish(stage, destination):
        publish(stage, destination)
        raise OSError("injected publication failure")

    monkeypatch.setattr(Path, "hardlink_to", unsupported_fs_operation)
    monkeypatch.setattr(shutil, "copy2", observe_copy)
    monkeypatch.setattr(recording_io, "replace_existing", fail_after_publish)
    with pytest.raises(OSError, match="injected publication failure"):
        rec.write()
    assert recording_files(directory) == previous
    assert observed == [access, access]
    assert file_access(target) == access


@pytest.mark.parametrize("restore_fragment", [None, b"", b'{"seq":'], ids=["normal", "empty", "partial"])
def test_exfat_fallback_writes_and_rolls_back_without_hardlinks_or_acls(
    tmp_path, monkeypatch, restore_fragment,
):
    from server import recording_files as recording_io

    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "一。", {"en": "First."}))
    directory = rec.write(final=False)
    assert directory is not None
    previous = recording_files(directory)

    # 権限の引き継ぎに失敗した NTFS と、権限を持たない exFAT を区別する。
    monkeypatch.setattr(recording_io, "supports_file_permissions", lambda path: False, raising=False)
    monkeypatch.setattr(Path, "hardlink_to", unsupported_fs_operation)
    monkeypatch.setattr(recording_io, "create_protected", unsupported_fs_operation)
    monkeypatch.setattr(recording_io, "replace_existing", unsupported_fs_operation)

    # 公開途中で障害が起きても、exFAT フォールバック下で前回記録がロールバック保持される
    rec.add(make_utterance(2, "二。", {"en": "Second."}))
    original_replace = Path.replace
    original_copy = shutil.copy2

    def interrupt_restore(source, destination):
        if source.parent != directory and source.name == "transcript.jsonl":
            destination.write_bytes(restore_fragment)
            raise OSError(errno.ENOSPC, "injected restore failure")
        return original_copy(source, destination)

    def fail_second_replace(self, target):
        if self.name.startswith(".previous-") and Path(target).name == "transcript.en.md":
            raise OSError("injected disk error during exFAT replace")
        return original_replace(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_second_replace)
        if restore_fragment is not None:
            patch.setattr(shutil, "copy2", interrupt_restore)
        with pytest.raises(OSError, match="injected disk error during exFAT replace") as failure:
            rec.write()
    if restore_fragment is not None:
        assert any("injected restore failure" in note for note in failure.value.__notes__)
        # 再試行で復元した内容を、次の保存成功で上書きされる前に確認する。
        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", open_with_partial_jsonl)
            with pytest.raises(OSError, match="injected JSONL failure"):
                rec.write()
    assert recording_files(directory) == previous

    # 再試行でハードリンク・ACL なしのまま正常に完了する
    assert rec.write() == directory
    rows = [json.loads(line) for line in (directory / "transcript.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [row["seq"] for row in rows] == [1, 2]
    assert (directory / "transcript.en.md").read_text(encoding="utf-8").endswith("Second.\n")


def test_exfat_fallback_never_swallows_permission_error(tmp_path, monkeypatch):
    from server import recording_files as recording_io

    rec = SessionRecorder(tmp_path, ["en"])
    rec.add(make_utterance(1, "一。", {"en": "First."}))
    directory = rec.write(final=False)
    assert directory is not None
    previous = recording_files(directory)
    rec.add(make_utterance(2, "二。", {"en": "Second."}))

    def deny_protected(*args, **kwargs):
        raise PermissionError("access denied on protected file")

    monkeypatch.setattr(recording_io, "create_protected", deny_protected)
    with pytest.raises(PermissionError, match="access denied on protected file"):
        rec.write()
    assert recording_files(directory) == previous


@pytest.mark.parametrize("second_offline", [False, True])
def test_live_append_recovers_missing_translation_before_new_utterances(tmp_path, second_offline):
    rec = SessionRecorder(tmp_path, ["en"])
    first = make_utterance(1, "一。", {})
    path = rec.append_utterance(first)
    first.translations["en"] = Translation(lang="en", text="First.", engine="fake", mt_ms=5)
    second = make_utterance(2, "二。", {"en": "Second."})
    offline = path.rename(tmp_path / "offline")
    with pytest.raises(OSError):
        rec.append_translation(first, "en", rec.snapshot_entry(first))
    if second_offline:
        with pytest.raises(OSError):
            rec.append_utterance(second)
    offline.rename(path)

    unrecorded = make_utterance(99, "記録外。", {"en": "Off."})
    assert rec.append_translation(unrecorded, "en") is None
    if not second_offline:
        rec.append_utterance(second)
    third = make_utterance(3, "三。", {})
    rec.append_utterance(third)

    # 終了時の保存に頼らず、逐次記録だけで復元できること。
    assert [json.loads(line)["seq"] for line in path.read_bytes().splitlines()] == [1, 1, 2, 3]
    assert load_jsonl_entries(path) == [rec.snapshot_entry(utt) for utt in (first, second, third)]


def test_provisional_save_supersedes_a_failed_translation_append(tmp_path):
    rec = SessionRecorder(tmp_path, ["en"])
    first = make_utterance(1, "一。", {})
    path = rec.append_utterance(first)
    offline = path.rename(tmp_path / "offline")
    first.translations["en"] = Translation(lang="en", text="Old.", engine="fake", mt_ms=5)
    with pytest.raises(OSError):
        rec.append_translation(first, "en")
    offline.rename(path)

    first.translations["en"] = Translation(lang="en", text="New.", engine="fake", mt_ms=6)
    assert rec.write(final=False) == path.parent
    rec.append_utterance(make_utterance(2, "二。", {}))
    assert load_jsonl_entries(path)[0]["translations"]["en"]["text"] == "New."
    assert len(path.read_bytes().splitlines()) == 2


def test_live_append_recovers_failure_before_directory_creation(tmp_path):
    out = tmp_path / "recordings"
    out.touch()
    rec = SessionRecorder(out, ["en"])
    first = make_utterance(1, "一。", {})
    with pytest.raises(OSError):
        rec.append_utterance(first)
    out.rename(tmp_path / "offline")
    path = rec.append_utterance(make_utterance(2, "二。", {}))
    assert [entry["seq"] for entry in load_jsonl_entries(path)] == [1, 2]


def test_compact_entries_sorts_by_seq_after_transient_live_append_miss(tmp_path):
    rec = SessionRecorder(tmp_path, ["en"])
    u1 = make_utterance(1, "一。", {"en": "First."})
    u2 = make_utterance(2, "二。", {"en": "Second."})
    # u1 missed live append due to transient OSError; u2 succeeded on disk
    rec.add(u1)
    rec.add(u2)
    rec.append_utterance(u2)
    directory = rec.write(final=True)
    assert directory is not None
    rows = [json.loads(line) for line in (directory / "transcript.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [row["seq"] for row in rows] == [1, 2]
    ja_lines = (directory / "transcript.ja.md").read_text(encoding="utf-8").splitlines()
    assert ja_lines[2] == "- **10:30:00** 一。"
    assert ja_lines[3] == "- **10:30:00** 二。"


@pytest.mark.parametrize("translation", [False, True])
@pytest.mark.parametrize("tail", [b'{"seq":', b'{"seq":2,"ja":"\xe3\x81', None])
def test_append_recovers_next_line_after_interrupted_record(tmp_path, tail, translation):
    rec = SessionRecorder(tmp_path, ["en"])
    path = rec.append_utterance(make_utterance(1, "一。", {}))
    second = make_utterance(2, "二。", {})
    rec.add(second)
    complete = tail is None
    if complete:
        tail = json.dumps(rec.snapshot_entry(second), ensure_ascii=False).encode("utf-8")
    with path.open("ab") as f:
        f.write(tail)
    before = path.read_bytes()

    if translation:
        second.translations["en"] = Translation(lang="en", text="Second.", engine="fake", mt_ms=5)
        rec.append_translation(second, "en")
    else:
        rec.append_utterance(make_utterance(3, "三。", {"en": "Third."}))

    assert path.read_bytes().startswith(before)
    restored = load_jsonl_entries(path)
    expected = [1, 2] if translation else ([1, 2, 3] if complete else [1, 3])
    assert [entry["seq"] for entry in restored] == expected
    assert restored[-1]["translations"]["en"]["text"] == ("Second." if translation else "Third.")


def test_live_append_only_requests_write_access_while_tail_is_unchanged(tmp_path, monkeypatch):
    rec = SessionRecorder(tmp_path, ["en"])
    opens = []
    original = os.open

    def observe(path, flags, *args, **kwargs):
        if Path(path).name == "transcript.jsonl":
            opens.append(flags)
        return original(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", observe)
        for i in range(1, 9):
            path = rec.append_utterance(make_utterance(i, f"発話{i}。", {"en": str(i)}))

    assert [entry["seq"] for entry in load_jsonl_entries(path)] == list(range(1, 9))
    assert opens and all(flags & os.O_WRONLY for flags in opens)


def test_changed_tail_at_same_size_is_separated_from_the_next_line(tmp_path):
    rec = SessionRecorder(tmp_path, ["en"])
    path = rec.append_utterance(make_utterance(1, "一。", {}))
    info = path.stat()
    with path.open("r+b") as stream:
        stream.seek(-1, os.SEEK_END)
        stream.write(b" ")
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 3_000_000_000))
    rec.append_utterance(make_utterance(2, "二。", {}))
    assert [entry["seq"] for entry in load_jsonl_entries(path)] == [1, 2]


def test_live_append_with_write_only_access(tmp_path):
    rec = SessionRecorder(tmp_path, ["en"])
    path = rec.append_utterance(make_utterance(1, "一。", {}))
    mode = stat.S_IMODE(path.stat().st_mode)
    if os.name == "nt":
        subprocess.run(["icacls", path, "/deny", "*S-1-3-4:(RD)"], check=True, capture_output=True)
    else:
        path.chmod(0o200)
    try:
        if os.name != "nt" and os.access(path, os.R_OK):
            pytest.skip("実行ユーザーは書き込み専用ファイルも読める")
        with pytest.raises(PermissionError):
            path.read_bytes()
        rec.append_utterance(make_utterance(2, "二。", {}))
        with path.open("ab") as f:
            f.write(b'{"seq":')
        rec.append_utterance(make_utterance(3, "三。", {}))
    finally:
        if os.name == "nt":
            subprocess.run(["icacls", path, "/remove:d", "*S-1-3-4"], check=True, capture_output=True)
        else:
            path.chmod(mode)

    assert [entry["seq"] for entry in load_jsonl_entries(path)] == [1, 2, 3]
    assert len(path.read_bytes().splitlines()) == 4


def test_load_jsonl_entries_recovers_when_crash_truncates_utf8_multibyte_char(tmp_path):
    from server.recorder import load_jsonl_entries

    rec = SessionRecorder(tmp_path, ["en"])
    u1 = make_utterance(1, "光合成の説明。", {"en": "Photosynthesis."})
    u2 = make_utterance(2, "二酸化炭素と水。", {})
    rec.add(u1)
    jsonl = rec.append_utterance(u1)
    assert jsonl is not None
    directory = jsonl.parent
    rec.add(u2)
    rec.append_utterance(u2)

    raw = jsonl.read_bytes()
    # Cut right inside a 3-byte Japanese UTF-8 sequence on the second line
    cut = raw.rfind("二酸化炭素".encode("utf-8")) + 2
    jsonl.write_bytes(raw[:cut])

    entries = load_jsonl_entries(jsonl)
    assert [entry["seq"] for entry in entries] == [1]
    assert entries[0]["ja"] == "光合成の説明。"

    # write(final=True) also recovers cleanly without UnicodeDecodeError
    assert rec.write(final=True) == directory
    final_rows = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
    assert [row["seq"] for row in final_rows] == [1, 2]


def test_drain_live_not_blocked_by_language_refresh_behind_reconnect_replay():
    import asyncio
    import threading
    from server.caption_delivery import CaptionDelivery
    from server.config import AppConfig
    from server.mt.fake_engine import FakeTranslationEngine
    from server.roster import Roster
    from server.turn.assembler import Turn

    async def scenario() -> None:
        entered = threading.Event()
        release = threading.Event()

        class BlockingZhMT(FakeTranslationEngine):
            def translate(self, text_ja: str, target_lang: str) -> str:
                if target_lang == "zh":
                    entered.set()
                    release.wait(5.0)
                return super().translate(text_ja, target_lang)

        class DummySocket:
            async def send_json(self, _data) -> None:
                pass
            async def close(self, code: int = 1000) -> None:
                pass

        config = AppConfig()
        roster = Roster(config.limits)
        async def noop_notify(_code, _msg) -> None:
            pass
        cd = CaptionDelivery(roster, config, BlockingZhMT(["en", "zh"]), noop_notify)
        cd.start()
        try:
            c1 = await roster.add(DummySocket(), "student", "en")
            utt = cd.confirm(Turn(text="テスト。", t_start=0.0, t_end=1.0, asr_ms=10, closed_at=0.0, parts=1, reason="strong_end"))
            await cd.publish(utt, closed_at=0.0)
            await cd.drain_live(timeout=1.0)

            # Now c2 reconnects in zh (blocked in _replays) and c1 switches to zh (_history_refreshes)
            c2 = await roster.add(DummySocket(), "student", "zh")
            await cd.replay_history(c2, 0)
            cd.set_language(c1, "zh")
            assert await asyncio.to_thread(entered.wait, 2.0)

            # While replay+refresh are STILL blocked (release unset!), drain_live returns immediately
            await cd.drain_live(timeout=0.3)
        finally:
            release.set()
            await cd.stop()
            await roster.aclose()

    asyncio.run(scenario())
