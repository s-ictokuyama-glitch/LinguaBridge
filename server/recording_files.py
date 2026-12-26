"""授業記録一式の書き込みと公開。前回の完成版は公開が終わるまで保持する。"""

from __future__ import annotations

import errno
import logging
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

logger = logging.getLogger(__name__)

# ハードリンク・置換API に対して返す「機能非対応」エラーのみを対象とする。
# PermissionError（EACCES / ERROR_ACCESS_DENIED / EFS 暗号化 / ACL 不一致）や
# 容量不足（ENOSPC / ERROR_DISK_FULL）は決してフォールバックしない。
_UNSUPPORTED_WINERRORS = frozenset({1, 50, 87, 117, 120})
_UNSUPPORTED_ERRNOS = frozenset(
    code
    for name in ("EOPNOTSUPP", "ENOTSUP", "EXDEV")
    if (code := getattr(errno, name, None)) is not None
)


def _is_unsupported_fs_error(error: OSError) -> bool:
    if isinstance(error, PermissionError):
        return False
    if getattr(error, "winerror", None) in _UNSUPPORTED_WINERRORS:
        return True
    return error.errno in _UNSUPPORTED_ERRNOS


def _same_file(first: Path, second: Path) -> bool:
    try:
        return first.samefile(second)
    except OSError:
        return False


if sys.platform == "win32":
    from server.recording_windows import create_protected, replace_existing, supports_file_permissions
elif sys.platform == "linux":
    def supports_file_permissions(source: Path) -> bool:
        return True

    def create_protected(source: Path, stage: Path, created: Callable[[Path], None]) -> None:
        original = source.stat()
        # mode 0 で生成し、親の default ACL の有効マスクも最初は 0 にする。
        fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0)
        try:
            created(stage)
            empty = os.fstat(fd)
            if (empty.st_uid, empty.st_gid) != (original.st_uid, original.st_gid):
                os.fchown(fd, original.st_uid, original.st_gid)
            os.fchmod(fd, original.st_mode & 0o600)
            attributes = {key: os.getxattr(source, key) for key in os.listxattr(source)}
            inherited = {key: os.getxattr(fd, key) for key in os.listxattr(fd)}
            for key in inherited.keys() - attributes.keys():
                os.removexattr(fd, key)
            # セキュリティラベル等を先に設定し、ファイルを開ける ACL は最後に設定する。
            for key in sorted(attributes, key=lambda key: key == "system.posix_acl_access"):
                if inherited.get(key) != attributes[key]:
                    os.setxattr(fd, key, attributes[key])
            os.fchmod(fd, stat.S_IMODE(original.st_mode))
            if ({key: os.getxattr(fd, key) for key in os.listxattr(fd)} != attributes
                    or stat.S_IMODE(os.fstat(fd).st_mode) != stat.S_IMODE(original.st_mode)):
                raise PermissionError(f"授業記録のアクセス権を引き継げません: {source}")
        finally:
            os.close(fd)

    def replace_existing(stage: Path, target: Path) -> None:
        stage.replace(target)
else:
    def supports_file_permissions(source: Path) -> bool:
        return False

    def create_protected(source: Path, stage: Path, created: Callable[[Path], None]) -> None:
        raise OSError(errno.ENOTSUP, f"授業記録のアクセス権を引き継げないファイルシステムです: {source}")

    def replace_existing(stage: Path, target: Path) -> None:
        stage.replace(target)


def _create_like(source: Path, stage: Path, created: Callable[[Path], None]) -> bool:
    if supports_file_permissions(source):
        create_protected(source, stage, created)
        return True
    stage.touch(mode=stat.S_IMODE(source.stat().st_mode), exist_ok=False)
    created(stage)
    return False


def _link_or_copy(source: Path, destination: Path) -> None:
    try:
        destination.hardlink_to(source)
    except OSError as error:
        if not _is_unsupported_fs_error(error):
            raise
        # 退避・復元用のコピーは親ディレクトリごと片付ける。
        _create_like(source, destination, lambda _: None)
        shutil.copy2(source, destination)


class RecordingFiles:
    def __init__(self) -> None:
        self._last_line_end = 0
        self._unused_files: set[Path] = set()
        self._unused_dirs: set[Path] = set()
        self._recovery: tuple[Path, dict[str, bool]] | None = None

    def append_line(self, path: Path, line: bytes) -> None:
        stream: IO[bytes]
        try:
            stream = path.open("a+b")
        except PermissionError:
            stream = path.open("ab")
        with stream:
            size = stream.tell()
            if size and stream.readable():
                stream.seek(-1, os.SEEK_END)
                missing_break = stream.read(1) != b"\n"
            else:
                # 書き込み専用では、前回の成功位置から末尾が動いた場合だけ行を区切る。
                missing_break = size != 0 and size != self._last_line_end
            if missing_break:
                line = b"\n" + line
            stream.write(line + os.linesep.encode("ascii"))
            stream.flush()
            self._last_line_end = stream.tell()

    def _cleanup(self) -> None:
        for paths, remove in ((self._unused_files, Path.unlink), (self._unused_dirs, shutil.rmtree)):
            for path in paths.copy():
                try:
                    remove(path)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("授業記録の一時ファイルを削除できません: %s", path, exc_info=True)
                    continue
                paths.remove(path)

    def recover(self, directory: Path) -> None:
        """逐次追記や確定保存で記録を開く前に、中断した復元を終える。"""
        if self._recovery is None:
            return
        self._restore(directory)
        self._cleanup()

    def _restore(self, directory: Path) -> None:
        assert self._recovery is not None
        previous, attempted = self._recovery
        try:
            for name, existed in reversed(attempted.items()):
                target = directory / name
                if not existed:
                    target.unlink(missing_ok=True)
                    continue
                backup = previous / name
                if not target.exists() or not _same_file(target, backup):
                    # 復元にも失敗し得るので、完成版一式のリンクは消費しない。
                    restore = previous / f".restore-{name}"
                    # 前回のコピーが容量不足などで途中までしか書けていない場合がある。
                    restore.unlink(missing_ok=True)
                    _link_or_copy(backup, restore)
                    restore.replace(target)
        except OSError as error:
            error.add_note(f"授業記録の前回の完成版: {previous}")
            raise
        self._recovery = None
        self._unused_dirs.add(previous)

    @contextmanager
    def stage(self, directory: Path, names: list[str]) -> Iterator[dict[str, Path]]:
        previous = Path(tempfile.mkdtemp(prefix=".previous-", dir=directory))
        self._unused_dirs.add(previous)
        stages = {name: directory / f"{previous.name}.{name}" for name in names}
        existing: set[str] = set()
        protected_existing: set[str] = set()
        attempted: dict[str, bool] = {}
        try:
            if sys.platform == "linux":
                # 親の default ACL がディレクトリの owner execute を外す場合もある。
                previous.chmod(0o700)
            for name, stage in stages.items():
                target = directory / name
                try:
                    # 書き込み禁止の既存ファイルを rename 権限だけで更新しない。
                    fd = os.open(target, os.O_WRONLY)
                except FileNotFoundError:
                    stage.touch(exist_ok=False)
                    self._unused_files.add(stage)
                else:
                    os.close(fd)
                    _link_or_copy(target, previous / name)
                    existing.add(name)
                    if _create_like(target, stage, self._unused_files.add):
                        protected_existing.add(name)

            yield stages
            for name, stage in stages.items():
                target = directory / name
                if name in protected_existing:
                    # ReplaceFileW は失敗を返しても元の名前を移動している場合がある。
                    attempted[name] = True
                    try:
                        replace_existing(stage, target)
                    except OSError as error:
                        if not _is_unsupported_fs_error(error):
                            raise
                        stage.replace(target)
                elif name in existing:
                    attempted[name] = True
                    stage.replace(target)
                else:
                    stage.replace(target)
                    attempted[name] = False
                self._unused_files.discard(stage)
        except BaseException as error:
            if attempted:
                self._unused_dirs.remove(previous)
                self._recovery = previous, attempted
                try:
                    self._restore(directory)
                except OSError as recovery_error:
                    error.add_note(f"授業記録の前回の完成版: {previous} ({recovery_error})")
            raise
        finally:
            self._cleanup()
