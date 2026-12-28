import shutil
import subprocess
from pathlib import Path

import pytest


def _run_node_test(script: str, *, timeout: int = 20) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("ブラウザ音声処理の検証には Node.js が必要")
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [node, "--test", script],
        cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=timeout,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.timeout(120)
def test_audio_worklet_resampling():
    _run_node_test("tests/audio_worklet.cjs", timeout=90)


def test_teacher_audio_controls():
    _run_node_test("tests/teacher_audio_controls.cjs")
