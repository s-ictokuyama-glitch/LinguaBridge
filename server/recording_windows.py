"""授業記録の NTFS アクセス制御と、既存ファイルの属性を保つ置換。"""

from __future__ import annotations

import ctypes
import stat
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

_security = ctypes.WinDLL("advapi32", use_last_error=True)
_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
# Owner, group, DACL, mandatory integrity label, resource attributes and policy scope.
_SECURITY_INFORMATION = 0x01 | 0x02 | 0x04 | 0x10 | 0x20 | 0x40


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.DWORD),
        ("descriptor", ctypes.c_void_p),
        ("inherit_handle", wintypes.BOOL),
    ]


_kernel.CreateFileW.restype = wintypes.HANDLE


def _descriptor(path: Path) -> bytes:
    size = wintypes.DWORD()
    get = _security.GetFileSecurityW
    get(str(path), _SECURITY_INFORMATION, None, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor = ctypes.create_string_buffer(size.value)
    if not get(str(path), _SECURITY_INFORMATION, descriptor, size, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    return descriptor.raw


def create_protected(source: Path, stage: Path, created: Callable[[Path], None]) -> None:
    # この CreateFileW 呼び出しは元の EFS 暗号情報を引き継がない。平文を書く前に止める。
    if source.stat().st_file_attributes & stat.FILE_ATTRIBUTE_ENCRYPTED:
        raise PermissionError(f"暗号化された授業記録を更新できません: {source}")
    expected = _descriptor(source)
    descriptor = ctypes.create_string_buffer(expected)
    attributes = _SecurityAttributes(
        ctypes.sizeof(_SecurityAttributes), ctypes.addressof(descriptor), False
    )
    # CREATE_NEW、共有なし。権限の確認中に開いたハンドルが後の記録を読めないようにする。
    handle = wintypes.HANDLE(_kernel.CreateFileW(
        str(stage), 0x40000000 | 0x40000, 0, ctypes.byref(attributes), 1, 0x80, None
    ))
    if handle.value == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        created(stage)
        if _descriptor(stage) != expected:
            # 作成時に落ちることがある SE_DACL_AUTO_INHERITED も引き継ぐ。
            present = wintypes.BOOL()
            defaulted = wintypes.BOOL()
            dacl = ctypes.c_void_p()
            if not _security.GetSecurityDescriptorDacl(
                descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            error = _security.SetSecurityInfo(handle, 1, 4, None, None, dacl, None)
            if error:
                raise ctypes.WinError(error)
            if _descriptor(stage) != expected:
                raise PermissionError(f"授業記録のアクセス権を引き継げません: {source}")
    finally:
        _kernel.CloseHandle(handle)


def replace_existing(stage: Path, target: Path) -> None:
    # フラグ 0 で元の DACL、圧縮属性、名前付きストリーム等の継承失敗を無視しない。
    if not _kernel.ReplaceFileW(str(target), str(stage), None, 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())
