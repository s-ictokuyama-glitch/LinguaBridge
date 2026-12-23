"""主要 Markdown ドキュメントの相対リンク切れを検査する CLI。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_repo_contracts import check_markdown_links


def main() -> int:
    errors = check_markdown_links(ROOT)
    for err in errors:
        print(err, file=sys.stderr)
    if not errors:
        print("OK: markdown links verified")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
