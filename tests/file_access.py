"""一時ファイルの個別のアクセス権を設定し、OSから読み取る。"""

import os
import stat
import subprocess
from pathlib import Path


def restrict_file(path: Path, *, extra_reader: bool = False) -> None:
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
