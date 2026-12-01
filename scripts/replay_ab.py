"""交互に実行する E2E 比較と、各周回のレポートの読み取り。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml


def read_replay_result(directory: Path, *, missing_message: str | None = None) -> dict | None:
    report = next(iter(sorted(directory.glob("*-acceptance.json"))), None)
    if report is None:
        if missing_message:
            print(missing_message)
        return None
    results = json.loads(report.read_text(encoding="utf-8")).get("results")
    return results[0] if results else None


def run_replay_ab(
    root: Path,
    work_dir: Path,
    rounds: int,
    before_edits: dict[tuple[str, ...], tuple[str | int | float, str | int | float]],
    *,
    capture_output: bool = False,
) -> tuple[dict[str, list[dict]], bytes] | None:
    """設定を固定し、同じ周回内で before、after の順に計測する。"""
    original = (root / "config.yaml").read_bytes()
    work_dir = work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    runs: dict[str, list[dict]] = {"before": [], "after": []}
    if rounds <= 0:
        return runs, original

    before = yaml.safe_load(original)
    for (*parents, key), (expected, replacement) in before_edits.items():
        section = before
        for parent in parents:
            nested = section.get(parent) if isinstance(section, dict) else None
            if not isinstance(nested, dict):
                section = None
                break
            section[parent] = nested.copy()
            section = section[parent]
        if not isinstance(section, dict) or section.get(key) != expected:
            print(f"!!! config.yaml に '{key}: {expected}' が無いので before を作れない")
            return None
        section[key] = replacement

    with tempfile.TemporaryDirectory(prefix="replay-config-", dir=work_dir) as temp:
        configs = {name: Path(temp) / f"{name}.yaml" for name in runs}
        configs["before"].write_text(yaml.safe_dump(before, allow_unicode=True), encoding="utf-8")
        configs["after"].write_bytes(original)
        for index in range(1, rounds + 1):
            for name, config in configs.items():
                print(f"=== e2e {name} round {index}/{rounds} ===", flush=True)
                out = Path(tempfile.mkdtemp(prefix=f"{name}-{index}-", dir=work_dir))
                command = [
                    sys.executable, str(root / "scripts" / "replay_client.py"),
                    "--minutes", "2.0", "--engine", "hy-mt2",
                    "--out-dir", str(out), "--config", str(config), "--no-config-update",
                ]
                process = subprocess.run(
                    command, cwd=root, capture_output=capture_output,
                    encoding="utf-8" if capture_output else None,
                    errors="replace" if capture_output else None,
                )
                if process.returncode != 0:
                    print(f"!!! e2e {name} round {index}: 失敗 (exit {process.returncode})")
                    return None
                result = read_replay_result(
                    out, missing_message=f"!!! e2e {name} round {index}: レポートが出ていない",
                )
                if result is None:
                    return None
                runs[name].append(result)
    return runs, original
