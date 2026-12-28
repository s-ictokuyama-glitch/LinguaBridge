"""実際の一時ファイルに EFS 属性と複製 API の結果を注入する。鍵は作らない。"""

from __future__ import annotations

import os
import stat
from ctypes import wintypes
from pathlib import Path

import pytest

from server import recording_files
from server.recorder import SessionRecorder, load_jsonl_entries
from tests.file_access import file_access, restrict_file
from tests.unit.test_recorder import make_utterance, unsupported_fs_operation

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows の EFS と DACL の境界検査")


@pytest.fixture(autouse=True)
def require_plain_temp_directory(tmp_path):
    if tmp_path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_ENCRYPTED:
        pytest.skip("実際に暗号化された領域では EFS の模擬検査を行わない")


@pytest.fixture
def lesson(tmp_path):
    rec = SessionRecorder(tmp_path, ["en"])
    path = rec.append_utterance(make_utterance(1, "一。", {"en": "First."}))
    restrict_file(path)
    return rec, path


def simulate_efs(patch, directory, failure=None):
    from server import recording_windows as windows

    duplicated = []
    original_stat = Path.stat

    def encrypted_stat(path, *args, **kwargs):
        info = original_stat(path, *args, **kwargs)
        if not path.is_relative_to(directory) or (failure == "plaintext" and path in duplicated):
            return info
        if failure == "new-markdown" and path.name.endswith("transcript.ja.md"):
            return info
        if failure == "new-jsonl" and path.name.endswith("transcript.jsonl"):
            return info
        flags = info.st_file_attributes | stat.FILE_ATTRIBUTE_ENCRYPTED
        return os.stat_result(info, {"st_file_attributes": flags})

    def duplicate(source, destination, disposition, attributes, security):
        assert Path(source).is_relative_to(directory)
        assert Path(destination).is_relative_to(directory)
        assert disposition == 1  # CREATE_NEW
        duplicated.append(Path(destination))
        if failure == "api":
            return 50  # ERROR_NOT_SUPPORTED
        # セキュリティ記述子を実際の新規ファイルに適用する。EFS は呼ばない。
        handle = wintypes.HANDLE(windows._kernel.CreateFileW(
            destination, 0x40000000, 0, security, disposition, stat.FILE_ATTRIBUTE_NORMAL, None
        ))
        assert handle.value != wintypes.HANDLE(-1).value
        windows._kernel.CloseHandle(handle)
        return 0

    if failure == "descriptor":
        descriptor = windows._descriptor

        def mismatched(path):
            return descriptor(path) + (b"!" if path in duplicated else b"")

        patch.setattr(windows, "_descriptor", mismatched)
    if failure == "no-acl":
        patch.setattr(recording_files, "supports_file_permissions", lambda path: False)
    patch.setattr(windows._security, "DuplicateEncryptionInfoFile", duplicate)
    patch.setattr(Path, "stat", encrypted_stat)
    return duplicated


@pytest.mark.parametrize("hardlinks", [True, False])
def test_efs_recording_retains_access_before_writing_and_after_publish(lesson, monkeypatch, hardlinks):
    rec, path = lesson
    access = file_access(path)
    if not hardlinks:
        monkeypatch.setattr(Path, "hardlink_to", unsupported_fs_operation)
    duplicated = simulate_efs(monkeypatch, path.parent)
    original_open = Path.open
    observed = []

    def observe_open(stage, mode="r", *args, **kwargs):
        if mode == "w" and stage.name.endswith(path.name):
            observed.append((stage in duplicated, file_access(stage)))
        return original_open(stage, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe_open)
    assert rec.write(final=False) == path.parent
    rec.append_utterance(make_utterance(2, "二。", {"en": "Second."}))
    assert rec.write() == path.parent
    assert observed == [(True, access), (True, access)]
    assert file_access(path) == access
    assert [row["seq"] for row in load_jsonl_entries(path)] == [1, 2]
    assert (path.parent / "transcript.en.md").read_text(encoding="utf-8").endswith("Second.\n")


@pytest.mark.parametrize("failure", ["api", "plaintext", "descriptor", "no-acl", "new-markdown"])
def test_efs_failure_never_writes_unprotected_data(lesson, monkeypatch, failure):
    rec, path = lesson
    previous, access = path.read_bytes(), file_access(path)
    original_open = Path.open

    def reject_writes(stage, mode="r", *args, **kwargs):
        assert not mode.startswith("w"), "保護を確認する前に授業記録を書き込んだ"
        return original_open(stage, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        simulate_efs(patch, path.parent, failure)
        patch.setattr(Path, "open", reject_writes)
        with pytest.raises(OSError):
            rec.write()
    assert list(path.parent.iterdir()) == [path]
    assert (path.read_bytes(), file_access(path)) == (previous, access)
    simulate_efs(monkeypatch, path.parent)
    assert rec.write() == path.parent
    assert file_access(path) == access


def test_efs_directory_rejects_unencrypted_initial_append(tmp_path, monkeypatch):
    rec = SessionRecorder(tmp_path, ["en"])
    first = make_utterance(1, "一。", {})
    with monkeypatch.context() as patch:
        simulate_efs(patch, tmp_path, "new-jsonl")
        for _ in range(2):
            with pytest.raises(PermissionError):
                rec.append_utterance(first)
        with pytest.raises(PermissionError):
            rec.write()
        (path,) = tmp_path.glob("*/transcript.jsonl")
        assert path.read_bytes() == b""
    simulate_efs(monkeypatch, tmp_path)
    assert rec.append_utterance(first) == path
    assert [row["seq"] for row in load_jsonl_entries(path)] == [1]


def test_efs_duplication_requires_recording_request(lesson, monkeypatch):
    from server.recording_windows import create_protected

    _, path = lesson
    duplicated = simulate_efs(monkeypatch, path.parent)
    with pytest.raises(PermissionError):
        create_protected(path, path.parent / "other", lambda _: None)
    assert not duplicated
