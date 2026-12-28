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


def _check_identity(
    path: Path, expected: os.stat_result | None, actual: os.stat_result | None = None,
) -> None:
    if actual is None:
        try:
            actual = path.lstat()
        except FileNotFoundError:
            if expected is None:
                return
            raise
    if expected is None or not os.path.samestat(expected, actual):
        raise OSError(f"授業記録の保存先が入れ替わっています: {path}")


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


def _check_inherited_encryption(directory: os.stat_result, path: Path) -> None:
    if (
        sys.platform == "win32"
        and directory.st_file_attributes & stat.FILE_ATTRIBUTE_ENCRYPTED
        and not path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_ENCRYPTED
    ):
        raise PermissionError(f"授業記録の暗号化属性を引き継げません: {path}")


def _create_like(source: Path, stage: Path, created: Callable[[Path], None]) -> bool:
    if supports_file_permissions(source):
        if sys.platform == "win32":
            create_protected(source, stage, created, duplicate_encryption=True)
        else:
            create_protected(source, stage, created)
        return True
    info = source.stat()
    if sys.platform == "win32" and info.st_file_attributes & stat.FILE_ATTRIBUTE_ENCRYPTED:
        raise PermissionError(f"暗号化された授業記録のアクセス権を引き継げません: {source}")
    stage.touch(mode=stat.S_IMODE(info.st_mode), exist_ok=False)
    created(stage)
    return False


def _link_or_copy(source: Path, destination: Path, created: Callable[[Path], None]) -> None:
    try:
        destination.hardlink_to(source)
    except OSError as error:
        if not _is_unsupported_fs_error(error):
            raise
        _create_like(source, destination, created)
        shutil.copy2(source, destination)
    else:
        created(destination)


class RecordingFiles:
    def __init__(self) -> None:
        self._owned: dict[Path, os.stat_result] = {}
        self._unused_files: dict[Path, os.stat_result] = {}
        self._unused_dirs: dict[Path, os.stat_result] = {}
        self._recovery: tuple[Path, dict[str, os.stat_result]] | None = None

    def bind(self, directory: Path) -> None:
        self._owned[directory] = directory.lstat()

    def has_file(self, path: Path) -> bool:
        expected = self._owned.get(path)
        _check_identity(path, expected)
        if expected is None:
            return False
        _check_inherited_encryption(self._owned[path.parent], path)
        return True

    def _created(self, path: Path) -> None:
        self._unused_files[path] = path.lstat()

    @staticmethod
    def _needs_line_break(path: Path, expected: os.stat_result, actual: os.stat_result) -> bool:
        if not actual.st_size or (
            actual.st_size == expected.st_size and actual.st_mtime_ns == expected.st_mtime_ns
        ):
            return False
        # 中断や外部の書き込みで末尾が変わったときだけ読む。
        try:
            with path.open("rb") as stream:
                _check_identity(path, actual, os.fstat(stream.fileno()))
                stream.seek(-1, os.SEEK_END)
                return stream.read(1) != b"\n"
        except PermissionError:
            # 書き込みだけ許可されていても、前の断片とは行を分ける。
            return True

    def append_line(self, path: Path, line: bytes) -> None:
        expected = self._owned.get(path)
        flags = os.O_APPEND
        if expected is None:
            flags |= os.O_CREAT | os.O_EXCL
        fd = os.open(path, flags | os.O_WRONLY, 0o666)
        with os.fdopen(fd, "ab") as stream:
            actual = os.fstat(fd)
            if expected is None:
                self._owned[path] = actual
            else:
                _check_identity(path, expected, actual)
            _check_inherited_encryption(self._owned[path.parent], path)
            if expected is not None and self._needs_line_break(path, expected, actual):
                line = b"\n" + line
            stream.write(line + os.linesep.encode("ascii"))
            stream.flush()
        # Windows では書き込み用ハンドルを閉じた時点で更新時刻が確定する。
        updated = path.lstat()
        _check_identity(path, actual, updated)
        self._owned[path] = updated

    def _cleanup(self) -> None:
        for paths, remove in ((self._unused_files, Path.unlink), (self._unused_dirs, Path.rmdir)):
            for path, identity in paths.copy().items():
                if self._recovery:
                    previous, attempted = self._recovery
                    if path == previous or (path.parent == previous and path.name in attempted):
                        continue
                try:
                    _check_identity(path, identity)
                    remove(path)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("授業記録の一時ファイルを削除できません: %s", path, exc_info=True)
                    continue
                del paths[path]

    def recover(self, directory: Path) -> None:
        """逐次追記や確定保存で記録を開く前に、中断した復元を終える。"""
        current = directory.lstat()
        _check_identity(directory, self._owned[directory], current)
        self._owned[directory] = current
        if self._recovery is None:
            return
        try:
            self._restore(directory)
        finally:
            self._cleanup()

    def _restore(self, directory: Path) -> None:
        assert self._recovery is not None
        previous, attempted = self._recovery
        try:
            _check_identity(directory, self._owned[directory])
            _check_identity(previous, self._unused_dirs[previous])
            for name, staged in reversed(list(attempted.items())):
                target = directory / name
                try:
                    current = target.lstat()
                except FileNotFoundError:
                    current = None
                # 置換に失敗すると、公開名には旧版、新版、どちらもない場合がある。
                if current is not None and not os.path.samestat(current, staged):
                    _check_identity(target, self._owned.get(target), current)
                if target not in self._owned:
                    target.unlink(missing_ok=True)
                elif current is None or not os.path.samestat(current, self._owned[target]):
                    backup = previous / name
                    _check_identity(backup, self._unused_files[backup])
                    # 復元にも失敗し得るので、完成版一式のリンクは消費しない。
                    # FAT でも識別番号が変わらないよう、公開先と同じディレクトリで改名する。
                    restore = directory / f"{previous.name}.restore-{name}"
                    _link_or_copy(backup, restore, self._created)
                    _check_identity(restore, self._unused_files[restore])
                    _check_identity(target, current)
                    restore.replace(target)
                    self._owned[target] = self._unused_files.pop(restore)
                del attempted[name]
        except OSError as error:
            error.add_note(f"授業記録の前回の完成版: {previous}")
            raise
        self._recovery = None

    @contextmanager
    def stage(self, directory: Path, names: list[str]) -> Iterator[dict[str, Path]]:
        _check_identity(directory, self._owned[directory])
        previous = Path(tempfile.mkdtemp(prefix=".previous-", dir=directory))
        self._unused_dirs[previous] = previous.lstat()
        stages = {name: directory / f"{previous.name}.{name}" for name in names}
        protected_existing: set[str] = set()
        attempted: dict[str, os.stat_result] = {}
        try:
            if sys.platform == "linux":
                # 親の default ACL がディレクトリの owner execute を外す場合もある。
                previous.chmod(0o700)
            for name, stage in stages.items():
                target = directory / name
                if self.has_file(target):
                    # 書き込み禁止の既存ファイルを rename 権限だけで更新しない。
                    fd = os.open(target, os.O_WRONLY)
                    try:
                        _check_identity(target, self._owned[target], os.fstat(fd))
                    finally:
                        os.close(fd)
                    _link_or_copy(target, previous / name, self._created)
                    if _create_like(target, stage, self._created):
                        protected_existing.add(name)
                else:
                    stage.touch(exist_ok=False)
                    self._created(stage)
                    _check_inherited_encryption(self._owned[directory], stage)

            yield stages
            _check_identity(directory, self._owned[directory])
            for name, stage in stages.items():
                target = directory / name
                staged = stage.lstat()
                _check_identity(stage, self._unused_files[stage], staged)
                _check_identity(target, self._owned.get(target))
                # ReplaceFileW は失敗を返しても元の名前を移動している場合がある。
                attempted[name] = staged
                if name in protected_existing:
                    try:
                        replace_existing(stage, target)
                    except OSError as error:
                        if not _is_unsupported_fs_error(error):
                            raise
                        stage.replace(target)
                else:
                    stage.replace(target)
                del self._unused_files[stage]
            for name, identity in attempted.items():
                self._owned[directory / name] = identity
        except BaseException as error:
            if attempted:
                self._recovery = previous, attempted
                try:
                    self._restore(directory)
                except OSError as recovery_error:
                    error.add_note(f"授業記録の前回の完成版: {previous} ({recovery_error})")
            raise
        finally:
            self._cleanup()
