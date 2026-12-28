"""評価結果で入力資料やモデル・配布ファイルを上書きしない。"""
from collections.abc import Iterable
from pathlib import Path


def check_output_paths(
    outputs: Iterable[Path], inputs: Iterable[Path | None], directories: Iterable[Path],
) -> None:
    protected = {path.resolve() for path in inputs if path is not None}
    roots = {path.resolve() for path in directories}
    for path in outputs:
        target = path.resolve()
        if target in protected or any(target.is_relative_to(root) for root in roots):
            raise ValueError(f"入力と各出力には別々のファイルを指定してください。{path}")
        # ハードリンクだけは resolve しても別名のままなので、実体を照合する。
        if target.exists() and target.stat().st_nlink > 1:
            if any(p.is_file() and target.samefile(p) for p in protected) or any(
                p.is_file() and target.samefile(p) for root in roots for p in root.rglob("*")
            ):
                raise ValueError(f"出力先が入力または別の出力と同じファイルを参照しています。{path}")
        protected.add(target)
